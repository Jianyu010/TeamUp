# Shared CI suite contract

This page defines the interface shared by the nightly scenarios, performance benchmarks, weekly agent end-to-end tests, dashboards, and release scripts. Update this contract before changing a field, path, or command used by any of them.

## External CI admission

The base repository owns admission. Applying `ci/accepted` as admin or
maintainer to an open fork PR targeting main grants up to eight CI runs
(including the initial run) over seven days for that PR, author, fork,
branch and exact file set. The trusted label event records a digest in a
bot commit status. A bot comment points to the original revision. Recheck
the actor's live role, the latest label event and the digest before each
approval. A hold pauses new approvals. Removing the label revokes future
approvals. Reapply after a scope change, retarget, reopen or expiration.

The English and Simplified Chinese editions of the root README and
CONTRIBUTING guides are eligible for scoped CI, just like documentation
under `docs/`. Other root files still need manual review.

Only the current native pull_request run of pr.yml for the approved head
and current base can be approved. Validate its workflow identity and
unchanged workflow tree. Refuse ambiguous, oversized, sensitive or incomplete
diffs. Never execute a fork checkout in the controller. GitHub runs admitted
jobs on hosted runners under fork restrictions. A revocation cannot recall
a run already approved. The merge worker still requires a fresh maintainer
decision via ready. Existing manual workflow approvals remain available.
For sensitive paths in an otherwise admissible scope, record the digest
but never approve the native run automatically. A maintainer must inspect
and approve each such revision in GitHub. Successful manual runs can then
receive advisory review under the same scope and evidence checks. Admission
and advisory review need pull request write access to publish PR comments.
The comment points to evidence and grants no permission on its own.

GitHub may use the PR title instead of the workflow run name until a fork
run starts. For a pending approval require an exact workflow, event, source
repository, branch and head match. Check that the branch identifies exactly
one PR across open and closed PRs, that it has never changed target, that the
run was created during the PR, and that the fork and merge workflow trees
match main. A title alone never identifies a run. After startup require the
canonical PR number and base SHA in the run name for review and merge.

The queue routes fork review and main health by the workflow path
`.github/workflows/pr.yml` and event. GitHub can report the custom run
title as the run's name. The reviewer reads the native run by ID and
verifies the workflow and revision separately.

Count distinct native run IDs against admission. GitHub can record the
approval wait as attempt 1 and the first execution as attempt 2. Accept
that second attempt for advisory review only when GitHub confirms an
`action_required` first attempt for the same run, workflow and head.
Unrelated reruns do not trigger a new review.

## Final outside evidence

For outside PRs the merge worker validates the GitHub Actions bot as
status publisher. The manual route also verifies the final ready actor's
live maintainer role. On the admitted route require all jobs from a
single successful native pr.yml
run belonging to the PR, fork, branch, head and live main revision. If
main moves, push a new revision for fresh CI and request final review
again. The controller also checks live main before granting a pending run.
Manual workflow triage remains available for PRs outside admission.

## Fork review

After native CI succeeds, the merge queue may send the admitted public patch
as inert JSON to the private worker's existing text-only chat endpoint
(wire kind `label`). Never send credentials, run PR code, invoke the agent
review executable or grant tools to that model. Limit input to complete
text patches fitting the dispatch budget. Each review is tied to one PR,
base and head. Revalidate admission before publishing. Only bounded text
findings at P0, P1 or P2 may be displayed. An invalid response or missing
evidence requires manual review. Keep a single bounded text request per
revision, with up to 6,000 completion tokens for the model and its answer.
Request up to two high-confidence findings. An empty response is distinct
from a valid empty findings list. Report that condition explicitly without
publishing raw model output. Model output alone grants no merge authority.

Fork review sets `purpose: "fork_review"` in the text request. The private
worker requests JSON with `chat_template_kwargs.enable_thinking=false` so
the model can spend the completion budget on visible findings. The worker
only publishes the final answer when the provider reports `stop`. It
returns an empty answer on truncation and logs only the finish category
and token counts for diagnostics. Never export intermediate reasoning.
Other text requests omit the purpose and retain their existing behavior.
Deploy the worker before the caller. The old caller remains compatible.

## Automatic fork merges

A live maintainer `ci/accepted` grant may authorize the automatic route for
up to six added or modified Markdown guides with at most 200 changed lines
in total. The allowlist covers the root README and CONTRIBUTING, docs/README,
docs/modules/quickstart and direct children of docs/tutorials, including
translations. Require complete text patches, regular non-executable files,
an exact match to the changes in GitHub's merge tree, and no sensitive or
protected paths. Every other outside change needs a final `ready`.

The trusted fork reviewer records a PR-specific commit status only after
checking admission and CI and receiving a complete, valid zero-finding
result. Bind the evidence to the grant and scope, head, base, native run
and attempt. The merge gate and worker require the latest bot status and
verify the successful review job on the main-branch merge queue workflow.
Comments, prior advisory reviews and skipped jobs cannot authorize merging.
Any finding, malformed or missing answer or incomplete diff keeps the
automatic route closed. A maintainer can still use the existing ready route.

Recheck active admission, linked issue, hold and draft state, exclusive head,
live main, native checks and review evidence before merging the pinned head.
The automatic fork route cannot bypass a freeze. Revocation or a new label
event invalidates earlier evidence even if the head does not change.

## Directory layout

```text
tests/scenarios/
  README.md               # Scenario catalog with IDs, titles, coverage, and suite membership
  conftest.py             # Collects tests only for suites selected by TEAMUP_SCENARIOS and writes summary.json
  _stack.py               # Shared fixture that starts the Server, Client daemon, and MCP stdio session
  nightly/test_*.py       # Model-free functional scenarios (NS-xx)
  nightly_macos/          # Installed macOS app, managed SSH, and release discovery
  nightly_linux_updates/  # Installed Linux Server, maintenance notice, and deployment rollback
  perf/                   # Model-free performance benchmarks (NP-xx), python -m tests.scenarios.perf
  weekly/                 # Scenarios with real agents (WE-xx), python -m tests.scenarios.weekly
scripts/ci/               # Gate, merge, release, results publishing, and repo statistics (standard library only)
scripts/ci/release_feed/  # Verify uploaded artifacts and publish the public release feed
dashboards/site/          # Static dashboard pages, published to the root of the ci-data branch
```

The PR gate's `pytest` invocation uses the `testpaths` from the root `pyproject.toml` and **must exclude** `tests/scenarios/`. The `tests/scenarios/conftest.py` file uses `collect_ignore_glob` to skip all scenarios unless the `TEAMUP_SCENARIOS` environment variable includes the corresponding suite name.

## Running the suites

Run all commands from the repository root. Set up the Python environment with `uv sync --frozen --all-packages` and run each suite with `--no-sync`.

| Suite | Command | Time limit | Model calls |
| --- | --- | --- | --- |
| Linux nightly scenarios | `TEAMUP_SCENARIOS=nightly python3 -E -s -m scripts.ci.limited_step --limit 2040 --out results/nightly/step.json -- uv run --no-sync pytest tests/scenarios/nightly -m "not macos" -q -p no:cacheprovider` | 35 minutes including cleanup | No |
| Nightly performance | `uv run --no-sync python -m tests.scenarios.perf --out results/nightly/perf.json --budget 1680` | 30 minutes | No |
| Weekly agent end-to-end tests | `uv run --no-sync python -m tests.scenarios.weekly --out results/weekly/agents.json` | 90 minutes | Yes, via opencode and the csi gateway |
| Linux weekly pressure and recovery | `uv run --no-sync python -m tests.scenarios.perf --suite weekly --budget 3900` | 70 minutes | No |
| Windows weekly pressure and recovery | `uv run --no-sync python -m tests.scenarios.perf --suite weekly --budget 6000` | 110 minutes | No |

The Linux weekly performance job allows 90 minutes for setup, benchmarking and artifact upload. Within its 70-minute performance step, the runner has 65 minutes, leaving five minutes to stop child processes and save results. All 31 benchmarks passed in [35 minutes](https://github.com/Jianyu010/TeamUp/actions/runs/51162928148/job/158012637006). A run with a failing presence check took [49 minutes](https://github.com/Jianyu010/TeamUp/actions/runs/51149925091/job/157967445125). The budget caps the active benchmark and preserves an error row for every unfinished ID. Each benchmark keeps its own deadline.

The `TEAMUP_RESULTS_DIR` environment variable controls where the summary goes and defaults to `results`. The `conftest.py` file writes `results/nightly/scenarios.json`. The Linux workflow merges that file, `perf.json` and `step.json` into `results/nightly/summary.json` with `scripts/ci/results.py merge`. A collected scenario without a final result remains an error under its own ID.

On Linux, `scripts.ci.limited_step` gives the scenario command 2,040 seconds and reserves the last minute for cleanup and reporting. It reaps exited children, including adopted orphans. Only the command’s own exit status or signal determines its result. A timeout returns 124 and adds a `scenarios-step` error naming the limit in the schema-1 nightly part `step.json`. An ordinary exit or signal with successful cleanup adds no rows.

The supervisor names the failed phase in the row title (start, waiting or cleanup), without paths or command arguments. A signal is a command result, so its row title names the signal.

- If supervision setup or launch fails, `scenarios-start` records the failure and the wrapper returns 1. No command started, so the wrapper skips cleanup and leaves the performance output unset.
- Once the command starts, the wrapper always attempts cleanup, even if waiting fails. A wait error records `scenarios-wait` and returns 1.
- Cleanup stops only the wrapper’s descendants, including processes in separate sessions. If it cannot verify that all are gone, `scenarios-cleanup` records why performance was skipped. A successful exit becomes a failure (1). An existing failure code is preserved. If the command died by signal and cleanup failed, a separate `scenarios-step` row names the signal.

`no_children_left=true` says that the command was started and that no process is left. It never says that the scenarios passed. The wrapper writes this output to `GITHUB_OUTPUT` only after verified cleanup. This permits performance even after a nonzero exit, timeout or wait error. Any error row or missing part makes the report red.

The nightly report attempts to publish the summary and sets the merge freeze when the verdict is red. The report then fails the GitHub Actions run so its conclusion reflects the suite verdict.

### Performance runner

Both profiles use the registry in `tests/scenarios/perf/__main__.py`. The parent writes an unfinished error for every selected ID before starting work, then checkpoints each result in UTF-8. Each ID runs once in its own process and must return exactly one row for that ID and suite. A missing, malformed or mismatched result, unexpected exit or timeout is an error. Process groups on POSIX and Job Objects on Windows stop descendants on every exit, including a successful one.

The default hang limit is 600 seconds. NP-17 allows 1,200 seconds after a [656.9-second Windows weekly run](https://github.com/Jianyu010/TeamUp/actions/runs/51123798016/job/157876135256). NP-19 and NP-21 allow 1,800 seconds to cover their internal budgets of 300 + 300 + 480 seconds and 1,200 seconds respectively. NP-28 allows 720 seconds nightly and 1,200 seconds weekly for three separate setups and three load deadlines of 180 or 300 seconds each. NP-31 allows 1,200 seconds to cover its internal budget of 840 seconds. NP-34 allows 420 seconds to cover its internal 300-second deadline. The benchmarks retain their own deadlines. On Windows every one of these limits, every benchmark's own deadline, and the shared scenario and browser waits are twice as long (`_stack.allow`), because its runners are slower. The job limits and `--budget` don't change. With `--budget SECONDS`, the runner also caps each child at the time left. With less than 60 seconds left, unstarted IDs get error rows. Linux nightly passes `--budget 1680` inside the 30-minute performance step, reserving two minutes to stop the process tree and write results. Failed children report a bounded diagnostic and log tail. The parent withholds private desktop and private-room output except for NP-29's sanitized seed line and diagnostics generated by the runner.

The Windows workflow reads reviewed IDs using `python -E -s -m scripts.ci.scenario_exclusions --suite SUITE`. It passes them as comma-separated `TEAMUP_SCENARIO_EXCLUDE` to the main run. The runner logs the IDs it drops and ignores IDs belonging to other runners. Use `TEAMUP_SCENARIO_ONLY` for a mixed NS and NP selection. The performance CLI accepts only benchmark IDs for its suite in `--only`. Write informational results to a separate directory and run `report --results DIR` to warn about passing exceptions. The report identifies malformed result files and missing IDs. Only the parent interprets the two environment lists. Setting both to nonempty values is an error. The informational report returns an error for each excluded ID missing from its input. Use `--prefix NS-` or `--prefix NP-` to limit the report to the IDs one job ran. The judge rejects stale entries against the Linux results.

### Binding handoff evidence

Weekly NP-27 floods several rooms while a shared member changes between two independently stored Client sessions. It runs both voluntary and forced handoffs, advances the Server's test clock across cooldown, and records swap latency, recovery latency and the counts of pings and unique committed replies. Each seed ping must reach the incumbent before its handoff. The successor must receive every still-unhandled ping and reply under the same member ID. Every stage has a deadline.

Weekly WE-09 uses real agents to force a same-account handoff after the original agent has seen the outstanding mentions. The judge checks the Server binding, room replies keyed by the original event IDs, task history and the displaced agent's tool calls after its notice. The original task history through the incumbent's checkpoint must remain intact. The successor may append progress to that task under the same member ID before finishing it. The existing scripted weekly mode uses the same Server, Client and MCP operations.

### Desktop profile switching

Weekly NP-30 runs the main process of the macOS and the WSL desktop app, each with three saved profiles that have their own Server and Client. Only Electron and the Keychain are replaced. A seeded random walk mixes ordinary switches with a connection that cannot be opened, a withdrawn selection, a selection overtaken by a later one, answers that arrive after the window has left, and a Client that has stopped. After every round the window must show the selected profile and nothing of any other, and the two profiles with agents must still have their original Client processes. At the end no launcher and no additional Client may be left. A failure names the platform, the seed and the last rounds. See [Switching profiles](../modules/profile-switching.md).

### Desktop room convergence

NP-22 through NP-26 compare the final roster badges and unreachable members against a fresh Server presence observation on each check within the same 35-second wait. A heartbeat may expire while the room opens. NP-24 requires the shared writer to stay online during verification and NP-25 requires all churn writers online. Before verifying each room, the fixture refreshes only these writers with their final disabled reachability outside the measured workload. NP-26 separately checks actual heartbeat expiry without those refreshes. Every room still requires the exact authorized transcript in Server order.

### Codex batching load

NP-28 submits room mentions to the real Server and drives the real Client through its platform IPC interface. A load deadline or assertion failure reports the load, stage, elapsed time and exception type and retains completed loads’ metrics. HTTP failures, including transport timeouts and unsuccessful status codes, keep their error verdict and traceback with the same stage information. Other unexpected exceptions during setup or execution keep the original traceback and add a stage note with the exception type only. A local Codex app-server fixture holds an unrelated turn open and records queue adds, edits, and the exact input that reaches each started wake turn. The fixture then completes the turn. Between phases, the room leader publishes a new Board for one room and the sessions read and acknowledge it. Multi-room profiles exercise batches containing both revised and original Boards.

| Profile | Nightly mentions | Weekly mentions | Target mentions per second | Codex sessions | Rooms | Board versions |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Single room | 24 | 240 | 12 | 1 | 1 | 1 |
| Shared rooms | 72 | 720 | 36 | 2 | 2 | 2 |
| Long messages | 180 | 1,800 | 90 | 3 | 4 | 3 |

The benchmark requires one outstanding wake per thread at most and checks that edits preserve the submission ID, client message ID, and existing event ID prefix. It compares each turn to the original mentions and authorized Board content. It checks one group per room and Board version, the count and increasing event IDs within each group, groups in first appearance order, and increasing event ID ranges across turns on a thread. Every mention must appear in exactly one processed turn. It also checks the 64-mention and 36,000 rendered byte caps and an empty unprocessed inbox on the Server after completion through Client IPC. The first queue add and edit in each phase are synchronized before the paced arrivals begin. Wake latency includes the controlled time spent waiting in the fixture queue.

```sh
uv run --no-sync python -m tests.scenarios.perf --quick --only NP-28
uv run --no-sync python -m tests.scenarios.perf --suite nightly --only NP-28
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-28
```

On 2026-12-03, a local run on macOS arm64 with 12 logical CPUs and Python 3.13.13 processed all 276 Nightly mentions in 19.8 seconds and all 2,760 Weekly mentions in 140.5 seconds. The Weekly profiles queued 4, 12, and 180 items and edited those items in place 6, 24, and 36 times, respectively. Short-message batches reached 64 mentions and the largest long-message batch rendered 33,381 bytes.

With the grouped prompt format, the same environment processed all 276 Nightly mentions in 20.4 seconds and all 2,760 Weekly mentions in 135.4 seconds. The Weekly profiles reached 64 mentions for short messages and 35,867 rendered bytes for long messages. The four NS-36 cases passed against the grouped format, covering steer races and binding handoff.

### Interrupted connection changes

Weekly NP-31 changes one Workspace between SSH and HTTPS 30 times (6 in quick mode) through the settings helper, as the desktop does ([client-console.md](../modules/client-console.md#changing-a-workspaces-connection-577)). Most rounds are interrupted: the helper is killed while the new connection is being proven, while the Client stops or right after the profile is written, the Client is killed during the proof, or the connection just written goes away. The SSH side is a local forward that speaks the desktop's provider protocol. NS-50 covers one uninterrupted change each way over a real OpenSSH server.

An agent posts and is mentioned throughout. After each round the profile must be exactly one of the two whole connections and the Client's sessions and record keys must be unchanged. At the end every post and mention must be in the room history exactly once, and every mention exactly once in `teamup_notifications`. Every mention must have woken the agent, except a wake whose submission a Client stop interrupted (`unknown` or `failed`), one per round at most; the metrics count these. The seed chooses the order of the interruptions, and the metrics keep how each round ended. The exact moment of an interruption varies between runs.

```sh
TEAMUP_CONNECTION_CHURN_SEED=20260577 uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-31
```

### Personal Server recovery

Weekly NP-33 runs three loads with real Clients and Servers on their own data directories, at the same time. It measures no speed. **Crashes** kill the Server under a writing agent, and in every third round the Client. Every acknowledged message must be in the history once and in order, with the same session and the same single account. **Launches** start six Clients at the same moment on one directory, the first time an empty one. Exactly one Server may serve it. **Updates** give the database the schema of the last release and open it with a new installation. Every account, member, room and message must still be there, and the process that serves must be the new one.

A real older build cannot take part yet, because no release has a personal Server. Native Windows has no personal Server, so NP-33 is excluded there.

```sh
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-33
```

### Managed worker load

Weekly NP-34 runs one temporary Server and account with six rooms at once (two in quick mode). Each room has a leader Client and three receiver Clients, each with its own stand-in worker command line; the seed chooses the handoff room, the ageing room and the tool each receiver shares. Every room drives the same public sequence: the first receiver launches until its offer is exhausted and the next launch is refused; the second receiver's lease is observed renewing, its selection changes (the old offer ID becomes invalid), it launches once and withdraws with "Stop sharing"; one room changes leadership and the new leader shares again with the receiver, with the budget shared across the change; another stops a receiver Client in the middle of a turn, after which the worker process ends and the offer ages out within a minute. No launch may exceed the budget or start after a withdrawal, an expired offer or a leadership change, and no process may remain at the end. The benchmark reports `worker_launch_latency`, `worker_offer_listing_latency`, `worker_offer_publish_latency`, `worker_offer_withdraw_latency` and `worker_offer_aging`. Native Windows cannot host a managed worker, so NP-34 is excluded there.

```sh
TEAMUP_WORKER_LOAD_SEED=20261230 uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-34
```

### Private room pressure

Weekly NP-29 uses a controlled Server clock and creates 120 private rooms (105 in quick mode). The seed chooses overlapping trusted pools, sessions, handoffs and the order of concurrent work. The benchmark distinguishes permanent pool loss from trusted leadership grace expiry, checks recovery before the deadline and races revival requests. A guest keeps public rooms active across repeated trusted team outages while a quiet control archives for inactivity.

The benchmark must observe more than 100 grace closures and verify cleanup of every expired production copy. Read-only persistence checks distinguish scrubbed tombstones and deleted content from API denial. Success and failure metrics retain transition counts, the seed and a bounded trace of synthetic operations. Replay the workload with the same profile and seed. Concurrent completion order can vary.

```sh
TEAMUP_PRIVATE_PRESSURE_SEED=20260323 uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-29
```

On 2026-12-15, local runs on macOS arm64 with Python 3.13.13 passed for seeds 20260323, 7 and 991 in 5.6–5.8 seconds each. Each run verified 116 grace closures, three permanent pool losses, 119 purges and five public reconnects. The runs verified 31, 31 and 34 handoffs respectively. Adding `--quick` with the default seed verified 101 grace closures and 104 purges in 5.1 seconds.

### Hidden room histories

Weekly NP-32 plays 60 seeded histories of 40 random steps, with one planned sequence each, in which one room is hidden, opened and hidden again; some end with a forced removal from the open room. It restores the Server's database from after every step with the final reconciliation ledger. It uses no model: `tests/server/src/teamup_server/visibility_histories.py` compares each restored database with the ledger, the copy and the live Server. A failure reports the seed and every step. Three of these histories run on every pull request.

```sh
TEAMUP_HIDDEN_HISTORY_SEED=1000 uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-32
```

### Deployment scenarios

Automated CI runs on Linux and excludes tests specific to macOS, including checks of the macOS Client executed on Linux. Contributors can still run these tests locally. Shared Client behavior, release-feed contracts, and Linux Server tests remain in CI. Tests specific to macOS in a mixed pytest suite carry the `macos` marker. The CI jobs deselect them. A test is not specific to macOS because it names that platform: one that passes `"darwin"` to shared code, or checks a macOS archive as data, runs on every runner and carries no marker. The directories, files and single tests this leaves outside every job are listed in `manual_tests` ([Test files no job runs](#test-files-no-job-runs)). Shared Client offline recovery (NS-21 and NP-18) runs on Linux through the shared desktop listener.

Nightly always requires the base scenarios and performance results. With deployment testing enabled, it also requires a successful Linux Server deployment job and its schema 1 artifact `nightly_linux_updates/scenarios.json` for the tested commit, including scenario `NS-32`. The report rejects missing, invalid, duplicate or skipped required evidence. It records macOS deployment as skipped by policy. Historical macOS verdicts remain readable in existing summaries.

To validate the Linux lane before rollout, dispatch Nightly with `deployment_e2e=true` and `release=false`. After that run passes, set `TEAMUP_NIGHTLY_DEPLOYMENT_E2E` to `enabled` to run the Linux lane on schedule. The report records a skip when rollout is disabled.

The macOS deployment scenarios run manually on a disposable macOS account with no TeamUp or SSH profile. From a clean checkout with Python 3.12, uv, and Node 22, run the commands below. Playwright connects to the packaged Electron app.

```sh
uv sync --frozen --all-packages --python 3.12
uv pip install --python .venv/bin/python playwright==1.65.2
npm --prefix client/macos/desktop ci
npm --prefix client/macos/desktop run package:mac
export TEAMUP_SHA="$(git rev-parse HEAD)"
export TEAMUP_TEST_DISPOSABLE_MAC=1
export TEAMUP_NIGHTLY_MAC_PACKAGE_DIR="$PWD/client/macos/desktop/dist"
TEAMUP_SCENARIOS=nightly_macos uv run --no-sync pytest -q tests/scenarios/nightly_macos
```

To reproduce the Linux job, use Linux with Python 3.12, `uv`, Playwright 1.65.2, and Chromium's headless shell. Set `TEAMUP_SHA` to the tested commit and run `TEAMUP_SCENARIOS=nightly_linux_updates TEAMUP_REQUIRE_BROWSER=1 uv run --no-sync pytest -q tests/scenarios/nightly_linux_updates`. The package CLI creates local candidate artifacts from the repository's wheel code and locked dependencies. The bad candidate serves on a separate loopback port so the test can write a message through it while the worker's configured health check fails. After rollback, the test checks that the previous message survives and the candidate's message is gone. The signed-in Client Console displays the terminal maintenance notice in both cases.

## Check granularity and load profiles

Report separately diagnosable behaviors as individual scenario entries with unique, stable IDs. Related checks may share an ID prefix and a fixture. Each entry records only its own verdict. A failure in one entry does not overwrite neighboring verdicts. A required `fail` or `error` still makes the suite red. Each runner saves completed verdicts as it goes. If it is interrupted, unfinished entries report errors and completed entries retain their results.

Use model-free, bounded workloads for both load profiles. Nightly uses hundreds of rooms and small task groups of 3, 4 and 5. Weekly uses thousands to tens of thousands of rooms and groups of 10, 30, 50 and 100 with scripted participants. The weekly load profile is separate from real-agent scenarios. Hold connected sessions, heartbeat activity and simultaneous sends as separately reported workload dimensions. Mark incorrect deliveries and failed operations with a failing verdict. Publish latency as metrics while comparable runner baselines are collected.

`python -m tests.scenarios.perf --suite weekly` writes `results/weekly/perf.json`, with `suite: "weekly"` and workload labels that distinguish scale. The weekly agent step writes `results/weekly/agents.json`. The workflow merges both files into `results/weekly/summary.json` and publishes the existing schema. Missing parts are errors. The standalone agent command keeps its existing default output. The weekly report records failures without freezing merges.

Desktop browser scenarios and warm-room performance cases require Playwright 1.65.2 and its Chromium headless shell. Nightly and weekly install the same browser tooling. Each Linux nightly job sets `PLAYWRIGHT_BROWSERS_PATH` to a fresh private directory under `RUNNER_TEMP` before installing Chromium. The installer and the browser scenarios use the same directory even when pytest isolates `HOME`. For local runs, export `PLAYWRIGHT_BROWSERS_PATH="$(mktemp -d)"` before installing the shell and keep it set through pytest. Linux gives Chromium preparation one ten-minute step. A shorter timeout can leave a privileged package installer holding the lock when a retry starts. Windows retries once within its existing step limit. Both keep the same packages. If preparation fails or times out, the affected browser cases still run and report their own failures.

Each browser job exports the outcome of its Chromium step as `chromium`. After platform coverage checks, the nightly and weekly reports put one `chromium-setup` error first if any preparation failed. It names all affected jobs and appears in both the summary table and the issue for the failed run. Successful or skipped preparation adds no row. For a failed case the table shows the first line of the last block of consecutive pytest `E` lines, without the marker. If there is no such block, it shows the last nonblank line. The table escapes separators and limits the detail to 160 characters. The stored detail is unchanged.

The warm-room cases keep the existing report schema and distinguish the Server load, browser observations, and local process resource metrics.

Run load and recovery checks on disposable loopback Servers and synthetic data. Keep databases, browser profiles, and snapshots in runner-owned temporary workspaces. Clean them after the checks and publish only results and bounded diagnostics. The recovery drill verifies restored data through the public API and does not use deployment data or credentials.

## Results file (schema 1)

```json
{
  "schema": 1,
  "suite": "nightly",
  "sha": "<40-character commit SHA>",
  "version": "0.1.1.dev3",
  "started_at": "2026-11-25T02:00:00Z",
  "finished_at": "2026-11-25T02:21:13Z",
  "host": "hp-laptop",
  "scenarios": [
    {"id": "NS-01", "title": "Workspace installs from the lockfile", "status": "pass", "duration_s": 41.2, "detail": ""}
  ],
  "metrics": [
    {
      "id": "NP-01",
      "name": "dm_delivery_latency",
      "unit": "ms",
      "labels": {"agents": 2},
      "stats": {"n": 200, "p50": 12.1, "p95": 20.4, "p99": 31.0, "mean": 13.0, "max": 44.2},
      "extra": {}
    }
  ]
}
```

- Valid values for `status` are `pass`, `fail`, `error`, and `skip`. The `detail` field summarizes the failure in 2,000 characters or fewer and must be free of secrets.
- The suite fails if any entry in `scenarios` has status `fail` or `error`, except a [Windows benchmark that was only too slow](#windows-benchmarks-are-baselines). A performance check records metrics and its own verdict. It reports an invariant violation as `fail` and a benchmark execution error as `error`.
- Label values must be scalars. The dashboard distinguishes series by platform, `name` and `labels` together. Round numeric values to one decimal place.
- The workflow supplies `sha`, `version`, and `host` through `TEAMUP_SHA`, `TEAMUP_VERSION`, and `TEAMUP_HOST` respectively. Write `null` for any missing values.

### Platforms

A scenario or metric may carry `"platform": "linux"` or `"platform": "windows"`. A missing value means Linux, so every existing record stays valid and the schema stays 1. A result is identified by platform and `id` together, so Linux and Windows may report the same ID. Writers do not emit `platform` for Linux, which keeps Linux output unchanged. The nightly validator rejects any other value, and rejects a row whose platform differs from the lane it came from.

The judge stamps the platform, not the Windows runner. `scripts/ci/nightly.py` and `results.py merge` read the Windows artifact as data and set `"platform": "windows"` on every row from it, whatever the file says. The lane that produced a file decides its platform. A Windows artifact whose rows lack the field therefore cannot be counted as Linux, and a runner that forgets to stamp cannot hide a gap.

Windows must cover what Linux covers. Every ID with a result other than `skip` in the Linux lane needs a result other than `skip` from Windows. A missing or skipped Windows result is an `error` entry that names Windows and lists the IDs. `windows_exclusions` in `.github/ci/policy.json` has one object per suite, such as `{"nightly": {"NS-05": "reason"}, "weekly": {}}`, mapping an ID to the reason Windows does not run it. An exclusion applies to its own suite only: a nightly exclusion has no effect on the weekly. An entry with an empty reason, or for an ID the Linux base lane did not report, is an `error` entry. An excluded scenario that runs on Windows and fails is still red. One that passes prints a `::warning::` so an outdated exception gets removed, and is not red. The Windows lane does not run an excluded ID: the workflow passes the suite's `windows_exclusions` to the runner, which drops those scenarios and benchmarks before they run, so an excluded ID is never reported and that warning no longer occurs in practice; a stale entry fails the nightly report instead. A failed, cancelled, timed-out or missing Windows job, or an unreadable Windows artifact, is an `error` entry that names Windows. One shared function checks coverage for both suites.

#### Windows benchmarks are baselines

Windows speed is monitored, not enforced. Correctness is still enforced.

A benchmark that ran out of time carries `"failure": "too_slow"` beside its real status, detail and metrics. The runner sets it when the benchmark hit its own deadline, a request or wait timed out, the benchmark exceeded its limit, or the run's budget was used up. It never sets it when any other error happened too, even one recorded before time ran out, and a result without it is judged strictly.

A hang or an expired wait counts as a timeout unless a delivery error is already known. A confirmed lost message, wrong answer or crash remains a failure, even if the benchmark also times out. The strict Windows scenarios check delivery itself: NS-09 for inboxes and wake-ups, NS-08B and NS-08C for DMs, NS-20B for sync catching up after a restart, and NS-36 for batched wakes.

On a Windows result whose ID starts with `NP-`, `too_slow` never turns a nightly or weekly red. It prints a `::warning::`, the job summary marks it `(too slow, recorded only)`, and the dashboard shows its status without counting it in the run's verdict. The nightly freeze, the `weekly-failure` issue and both releases follow the same verdict.

This covers nothing else. These stay red:

- a Windows benchmark that crashed, got a wrong answer, or whose own delivery check found a message missing;
- a Linux benchmark that fails for any reason, and any scenario (`NS-`) that fails on either platform;
- a failed, cancelled or timed-out Windows job, or a missing or unreadable results file;
- a Windows file without a result for a benchmark Linux ran (the coverage rule above);
- Windows benchmarks that ran with none passing and no metric recorded (`windows-baselines`), because then nothing is monitored.

The judge uses the platform it stamped from the artifact, never one the suite wrote.

For a scenario exclusion written as `covered-by: NP-11, NS-01 (reason)`, each comma-separated ID must appear in the Linux results, pass on Windows in the same suite and run, and have no exclusion of its own. A Windows benchmark that was only [too slow](#windows-benchmarks-are-baselines) also counts, provided it recorded at least one metric of its own. Weekly rejects a Windows artifact for a different suite or revision. A missing or malformed reference makes the report red. The pull request Windows Coverage check requires each pytest node named by a nightly, weekly or pytest exclusion to pass on Windows in that PR run. Missing, skipped and expected-failure outcomes cannot serve as coverage. Parameter values are part of the exact node ID. The PR checks reject malformed references and check named NP and NS targets against the benchmarks and scenario declarations for that suite.

- Nightly: the check compares the Linux base lane (`nightly/summary.json`) with `nightly_windows/summary.json`. `NS-32` and the other deployment lanes never count, whether deployment testing is on or off.
- Weekly: the check compares `perf.json` with the Windows performance file. It never applies to `agents.json`, so the real-agent scenarios (WE-01 to WE-11) are not required on Windows.

The Windows lane is off unless a workflow turns it on, and results are then exactly as before. `python3 -m scripts.ci.nightly` takes `--windows-enabled true` and `--windows <job conclusion>`. `python3 -m scripts.ci.results merge` takes `--windows-perf <path>` and `--windows-conclusion <job conclusion>` together. Both read their suite's `windows_exclusions` from `--policy`, which defaults to `.github/ci/policy.json`. The dashboard keeps separate rows and series for each platform. Failure messages, including the reason in a freeze or `weekly-failure` issue, add `(Windows)` after the ID of a Windows result. Release notes count the scenarios of each platform separately and mark Windows metrics. Records with no platform show as Linux and keep their existing series.

### Nightly Windows jobs

`.github/workflows/nightly.yml` runs two Windows jobs beside the Linux lane: `4 · Nightly Windows` for the scenarios and `4 · Nightly Windows Performance` for the benchmarks. Both are layer 4, `runs-on: windows-2025`, `timeout-minutes: 90` (the limit agreed in #599; report the measured phase and its duration instead of raising it), `main` only, `contents: read`. Their environment follows the pull-request Windows jobs in `pr.yml` — checkout without persisted credentials, Python 3.12, uv 0.11.14, a frozen sync and an isolated Playwright Chromium — because `windows.yml` no longer exists. The split keeps a slow or hanging benchmark from costing the scenario results.

- **What it runs.** The same `tests/scenarios/nightly` IDs (`-m "not macos"`) and the same `python -m tests.scenarios.perf` nightly profile as Linux, with no second ID list. Real agents on Windows are out of scope.
- **Drive.** The performance job keeps its databases on `D:` when the runner has it, in a private folder made by `teamup_server.main provision`. The runner's `C:` is far slower and varies more, which would hide real changes in the baselines.
- **Per-benchmark limits.** `python -m tests.scenarios.perf` runs each selected benchmark in its own process under its own wall-clock limit (`DEFAULT_LIMIT`, with per-ID overrides in `LIMITS`, above each benchmark's internal budget), because several benchmarks work inside `asyncio.to_thread`, which cancellation cannot stop. A benchmark that exceeds its limit is killed together with everything it started and recorded as `error` with "exceeded its Ns limit"; every other ID still runs. `--budget <seconds>` stops the runner from starting a benchmark it could not finish, so the job always uploads a complete results file, and the IDs it never started are `error` rows.
- **Results.** The scenarios job writes `results/nightly_windows/nightly/scenarios.json` and uploads `nightly-windows-<sha>-<attempt>`; the performance job writes `results/nightly_windows_perf/nightly/perf.json` and uploads `nightly-windows-perf-<sha>-<attempt>`. The report downloads both into `incoming/nightly_windows/` and merges them with `python3 -E -s -m scripts.ci.results merge --suite nightly_windows --out incoming/nightly_windows/summary.json …` before judging, so a missing artifact leaves an error row and the report is red.
- **Stalls.** The scenario suite writes `progress.log` in its results directory: when each scenario starts and ends, and the stacks of all threads of the pytest process each 300 seconds that one scenario runs. A Python thread writes the stacks, so a scenario that hangs while it holds the GIL leaves none. The file survives a step that is killed at its limit, whose own output does not. It is evidence only and is not judged.
- **Report.** `4 · Nightly Report` needs both Windows jobs and passes `--windows-enabled true --windows <success, or "scenarios: <result>" / "performance: <result>">`, so a red report names the Windows job that failed. A failed, cancelled or timed-out job, a missing or unreadable artifact, the wrong suite or SHA, a skipped required ID, or a failed scenario turns the summary red. A benchmark that was only [too slow](#windows-benchmarks-are-baselines) warns instead.
- **Freeze.** There is no new gate and no report-only period: the report's existing `scripts.ci.freeze set --source nightly` path freezes merges and holds the patch release exactly as a Linux failure does. A benchmark that was only too slow is the one exception, as described above.
- **Exclusions.** A scenario Windows cannot run goes in `.github/ci/policy.json` under `windows_exclusions.nightly` with its exact ID, a reason and the covering test, never as a skip marker. The reason starts with `covered-by: <node ID>` or `no-equivalent: <why>`, as the pull request list does. Neither Windows job runs an excluded ID: a step in each prints the suite's excluded IDs with `python -E -s -m scripts.ci.scenario_exclusions --suite nightly` and passes them as `TEAMUP_SCENARIO_EXCLUDE`, the scenario suite drops matching `scenario` markers before they are recorded, and the performance runner drops the IDs it owns and prints what it dropped. Only the Windows jobs set the variable, so Linux never drops a scenario. A stale entry fails the nightly report: if an ID is renamed or deleted, the Linux lane stops reporting it and `results.windows_coverage` turns the report red with "not reported by Linux"; an ID the Linux lane still reports is not stale. An excluded scenario that did run and fail would still be red. Proof runs use `release=false`.

### Pull request Windows coverage

The `3 · Windows …` pull request jobs (see [README.md](README.md)) must cover what the Linux layer 3 jobs cover, by the rule above, applied to pytest node IDs. `python3 -m scripts.ci.windows_pytest coverage` applies it by calling the same shared function, `results.windows_coverage`.

- **Test files.** Every Windows layer 3 pytest job keeps its temporary files, including the test databases, on the runner's `D:` drive, through `python -m scripts.ci.windows_pytest use-fast-drive`. A single flush to `C:` can stall for seconds, long enough to time out a healthy Client. A runner without `D:` uses `C:` and prints a warning.
  - **One command.** The nightly and weekly Windows performance jobs call the same command with the folder `tu-ci-np` and the extra variables their scenarios read (`--env`). It always sets `TEMP` and `TMP`.
  - **The drive's owner.** The hosted runner's `D:\` belongs to `NETWORK SERVICE`, and the Server refuses storage under a root with such an owner ([storage rule](../architecture/windows-server-storage-proposal.md)). The command therefore prints the root's owner and entries, gives the root to Administrators (`icacls D:\ /setowner *S-1-5-32-544`, the root alone), reads the owner back as a SID, and only then provisions the folder. It changes no entry and never touches the system drive.
  - **Only in GitHub Actions.** The new owner stays, so on a developer's computer the command would change a data drive for good. Before anything else it refuses to run unless `GITHUB_ACTIONS` is `true` and `GITHUB_ENV` is set: it prints `::error::`, exits 1, runs no command and creates nothing.
  - **Failure.** If the owner cannot be changed, or is not Administrators when read back, the command prints `::error::` and the step fails. If `provision` fails, the step fails too. In each case no variable is set for later steps. The command does not fall back to another drive, and the Server has no exception for CI.
  - **Shell.** The step runs in `bash`. In a `pwsh` step of the elevated runner a new folder belongs to Administrators instead of the runner's account, and `provision` refuses it as `private_path_owner_mismatch`.
- **Outcome files.** Every Linux and Windows layer 3 pytest job runs `python -m pytest -p scripts.ci.pytest_outcomes --outcomes-file <path>`. The plugin writes one JSON line per test phase, with `nodeid`, `when` and `outcome`. A test's result is the worst of its phases:
  - a pass in every phase is `pass`;
  - `xfail` and a skip are `skip`;
  - a strict `xpass` is `fail`, and a non-strict `xpass` is `pass`;
  - a failure in `call` or `teardown` is `fail`;
  - a failure in `setup` is `error`;
  - a passed setup with no `call` record is `error`.

  The key is pytest's node ID, which uses `/` on every platform. A node ID that names a runtime temporary directory (`pytest-of-`, `/var/folders/`, `/private/var/`, the runner's `_temp`, `AppData\Local\Temp`, `D:\tu-ci-tests`, `/tmp/tmp…`) is an `error` entry, because Linux and Windows could never match it. A literal path a test passes as a parameter is the same on both and is allowed. JUnit XML is kept for people to read; coverage reads only outcome files.
- **Exclusions.** `windows_exclusions.pytest` in `.github/ci/policy.json` maps an exact node ID to its reason. The reason starts with `covered-by: <node ID>[, <node ID>...] (<why>)` or `no-equivalent: <why>`. Every node a `covered-by:` reason names is checked. The job can check only that each named node passed on Windows, so a reviewer checks the rest: a covering node must assert the excluded node's property, not just exercise the same feature. A node that covers only part of that property is not a cover; the rest is a gap to fix, not an exclusion.
  - A Windows job deselects the listed IDs from its main run. The main run loads the list itself, with `-p scripts.ci.windows_pytest`: pytest reads the policy file and deselects the IDs, and it stops with an error when the list is missing or malformed. An empty object is valid: nothing is excluded, and every test runs. A shell never carries the list, and no Windows bash step uses a process substitution (`<(…)` or `>(…)`): it hides the exit status of its command and can crash Git Bash ([git-for-windows/git#6595](https://github.com/git-for-windows/git/issues/6595), #848). A separate step, with `if: ${{ !cancelled() }}` and a 5-minute limit, then runs the listed IDs that job collects and writes its own outcome file. It gives pytest those IDs as `@<file>` beside that outcome file, one ID per line and written afresh for each run, because a Windows command line holds only 32,767 characters (#1103).
  - The results of the listed tests never fail that step, with one exception: a listed test that aborts the process (`os.abort()`) ends it with exit code 3 on Windows, which is also the code of a pytest internal error, so it fails the job. A failure is recorded in the outcome file. The step's command has 4 minutes in all, of which collecting the tests may take 90 seconds. A listed test that hangs is stopped when they are over, and one that ends the pytest process stops the tests after it; both print a `::warning::` that names the IDs left without a result and, for the second, the exit code. The step has no `continue-on-error`, so anything else fails the job: a crash of the shell or of Python, a collection that fails completely or takes too long (when only some modules cannot be imported, this step prints a `::warning::` and runs the rest, and the main run fails), an error of pytest itself (exit codes 3 to 5), a pytest process that ends before the first listed test records a phase or after the last one is done, and the step's own limit.
  - An excluded test that fails is allowed. One that passes prints a `::warning::` so the entry gets removed.
  - An entry whose reason has neither prefix is an `error` entry. So is one that Linux did not report.
  - A `covered-by:` entry is also an `error` entry unless its named node passed on Windows in the same run. So an entry starts failing coverage when its covering test fails, turns flaky or is excluded itself; that is intended, and the fix is to repair the covering test or name another.
- **Chat tests (#1118).** The required `linux-st-chats` and `windows-st-chats` jobs take every top-level `tests/integration/test_own_chat_mark*` match out of the base ST jobs. Windows uses the same paths for the main and excluded runs. System test results requires both jobs to pass in this run. Windows Coverage requires both jobs and reads the Linux outcomes and both Windows outcome files.
- **Messages and joining.** The required `linux-st-messages-joining` job takes `tests/integration/test_message_controls.py`, `test_next_step_in_every_answer.py`, `test_joining_*` and `test_dsh_status.py` out of `3 · Linux ST`. The required `windows-st-next-step` job takes `tests/integration/test_next_step_in_every_answer.py` out of `3 · Windows ST`; the other files of that group are already in `ST · Joining` and `ST · Identity`. The base jobs leave the files out with `--ignore-glob`, in the main run and in the run of the listed exclusions. A new file runs in `3 · Linux ST` by itself unless somebody lists it elsewhere. System test results requires the new Windows job to pass in this run. Windows Coverage requires both new jobs and reads their outcome files.
- **Member origins and worker answers.** Windows Identity runs the top-level `test_dsh_*` paths and Windows Origins takes the top-level `test_member_origin_*` paths, including the same selection for excluded cases. Both feed System test results. Linux Workers Mentions runs early mentions and Linux Workers Answers runs finished answers. Windows Coverage requires both parts of each split and the Server Core unit outcomes.
- **Split jobs.** Windows Coverage requires `success` from every job in its `needs` in the current run, so a part added by a later split is required even if nobody adds it to the list of split parts. That list names the parts of the splits, `linux-st-identity` among them, and each has to be in `needs`: it guards only against a part that vanished from the workflow, which the loop over `needs` cannot see. A failed part fails coverage even if it uploaded readable outcomes.
- **Union.** Coverage compares all Linux outcomes with all Windows outcomes, not job by job, because the jobs do not pair up. Every job that writes an outcome file is in the coverage job's `needs` and has its file on the command line; `test_windows_pytest.py` checks this, because a Linux file left out would make the comparison weaker without any error. A node is a Windows pass only if every Windows result for it is a pass.
- **Errors.** A Linux result other than `skip` with no Windows result (`missing`), or with only a Windows skip, is an `error` entry unless the node is excluded. A Windows failure of a node that is not excluded already fails its own Windows job.
- **Runs that never finished.** `3 · Windows Coverage` runs only when every upstream job completed. If any was cancelled or skipped, for example on a draft, it ends `skipped`, which the gate treats as no verdict. It fails when an expected outcome file is missing or unreadable, or when any `error` entry remains. For every required check, a cancelled run is ignored only when a newer run of the same workflow and trigger on that commit replaced it. Otherwise it blocks, because GitHub reports a job that hit its `timeout-minutes` as `cancelled`. Cancelling a hand-started run therefore blocks that commit until another hand-started run passes or a new commit is pushed.
- **Reruns.** Outcome artifacts are named per job, without the run attempt, and uploaded with `overwrite: true`. When one job is rerun, coverage therefore reads the newest result of every job.
- **Release matrix.** `tests/contract/backend_parity/run_matrix.py --release` is not pytest and is outside coverage. It must pass in full on Windows, with no exclusions. The result of `3 · Windows Contract` enforces this.

### Linux unit coverage

The Linux worker integration jobs report outcomes to Windows Coverage and produce no unit coverage files. Five Linux unit jobs measure coverage of the same packages, and `3 · Linux Coverage` judges them together. [README.md](README.md) lists the jobs and what each runs.

- **Parts.** A unit job with the workflow ID `<job>` runs pytest with `--cov --cov-report= --cov-fail-under=0` and `COVERAGE_FILE=results/<job>.coverage`, and uploads that file as the artifact `coverage-<job>`, with `overwrite: true` so that a rerun replaces it. A part has no minimum of its own, because one job alone covers less than the whole.
- **Verdict.** `3 · Linux Coverage` needs all the unit jobs, downloads every `coverage-*` artifact and runs `python -m scripts.ci.linux_coverage --dir coverage`, with the `needs` context as JSON in `NEEDS`. It combines the parts and fails when the total is below `fail_under` in `[tool.coverage.report]`, with the comparison `pytest --cov` makes.
- **Errors.** It also fails, and prints no total, when a unit job ended other than `success`, or when a part is missing, unreadable or without a measured line, holds the same measurements as another part, or belongs to no job in `needs`. A `fail_under` that is absent or zero is an error too.
- **Skipping.** The job's condition is `!cancelled()`, so it runs after a unit job that failed or hit its time limit, and fails. It is skipped on a draft, where the unit jobs are skipped as well, and when the whole workflow run is cancelled, so that a superseded run does not hold up the newer one. A skip never lets a pull request through: the gate reads `skipped` as no verdict, so a required check that was only skipped blocks the merge, and a unit job that failed or was cancelled blocks it on its own. No unit job or step may ignore a failure: `test_linux_coverage.py` refuses `continue-on-error` and anything chained to the pytest command.

### Test files no job runs

Every test file either runs in a workflow job or is listed with the reason no job runs it and the command that runs it by hand. `python3 -m scripts.ci.unrun_tests` checks this from the workflow files and the test files, and `tests/scripts/ci/test_unrun_tests.py` runs the check in `3 · Linux UT` and `3 · Windows UT`. Which job runs a file is not part of the rule. Two directories are shared between jobs, and there each file runs in exactly one of them: the unit tests (`test_linux_coverage.py`) and `tests/system/`, whose `test_console_*.py` files run in `ST · Console` and all others in `ST · 跨组件`, on Linux and on Windows alike (`test_system_jobs.py`). A pull request that adds a test file no job would run therefore fails until the file's directory joins a job or the file is listed.

- **Names.** A Python test file is named `test_*.py` or `*_test.py`. A Node test file is named `*.test.cjs`, `*.test.mjs` or `*.test.js`. Both live under `tests/`. A file with one of these names outside `tests/`, and a file named `*.spec.*`, `*.test.ts`, `*.test.tsx` or `*.test.jsx` anywhere, is an error, because no job would collect it. Hidden directories, `node_modules`, `dist`, `build` and `__pycache__` are not searched.
- **Workflows that count.** A workflow counts when it starts without a person: its `on` key, quoted or not, names `pull_request`, `push` or `schedule` on its own line or as a key indented by two spaces, or because `cadence` in `policy.json` names it and `gate-tick.yml` dispatches it. A workflow that only has `workflow_dispatch` does not count. Neither does a job or step whose `if:` is written `false` or `${{ false }}`, with or without a comment after it; no other spelling is read as never running. The check drops comments before it reads anything: a `#` at the start of a line or after a blank, outside quotes that open and close on that line, and all that follows it, in YAML keys and in scripts alike. A `#` inside a word (`${#files[@]}`, `a#b`) is no comment, and after a quote that is left open on the line everything is kept; a quote that a backslash escapes outside quotes (`\"`) opens none. In a script written as a block (`run: |` or `run: >-`) a `#` after a blank that a backslash escapes (`\ #`, but not `\\ #`) is no comment either. In any other YAML value the backslash means nothing, so the comment starts there. A comment line ends a command that the line before continues, as in the shell, and in a folded block (`>`) a comment hides everything below it in the block. A step's script is its own `run:` key; a step with `uses:` has none, whatever its `with:` holds.
- **Python.** The file must be at or below a path given as an argument to a `pytest` command. The check reads the step's script as text: it drops comments, joins continued lines without adding a blank, cuts the script into commands at a new line, `;`, `&&`, `||`, `|`, `&` and a parenthesis, and splits each command into words. A command counts when the word `pytest`, or a path that ends in `/pytest`, stands at its start or after only `uv`, `run`, `python`, `python3`, `py` and their options; shell keywords and variable assignments in front are passed over. When other words stand before it, the command is an error, unless it starts with `echo`, `ls`, `cat`, `test`, `[` or `:` or has the word `install` before `pytest`: those run no test. The step that only runs the listed Windows exclusions has no such word and does not count. Among the arguments, a path counts when it is not the value of an option and not the target of a redirection: the check knows which pytest options take no value and reads every other option without `=` as taking the next argument. `./tests/x` and `tests/x/` are `tests/x`. A wildcard matches within one path segment, as the shell expands it. A path the command ignores with `--ignore` or `--ignore-glob` does not count. An `--ignore-glob` pattern is tried as pytest tries it: from the repository root, on the file and on each directory above it, with a `*` that crosses `/`. The check compares an ignored value as written and does not normalise it: after one leading `./` and one trailing `/` are set aside, a value with an empty, `.` or `..` segment is an error, and so is one with a variable. A command with an option that makes pytest run nothing does not count: `--collect-only`, `--co`, `--setup-only`, `--setup-plan`, `--fixtures`, `--funcargs`, `--fixtures-per-test`, `--markers`, `--help`, `-h`, `--version`, `-V`. A job must name a directory below `tests/`: `pytest` or `pytest tests` alone does not count, nor does a path held in a variable or a node ID. A file under `tests/scenarios/<suite>/` counts only when the command names that suite's directory and the job's text sets `TEAMUP_SCENARIOS` to include the suite.
- **Markers.** A file does not run in a job that deselects a marker which every test in the file carries, through `pytestmark` in the module or in its class, or a decorator on each test or its class. A marker is read when it is written `<name>.mark.x` or `mark.x`, called or not; the check does not ask what `<name>` is. `pytestmark` is read in one form: `pytestmark = <marker>`, or a list or tuple of markers, once, as a statement of the module or of the class itself, with or without an annotation. A file that binds the name `pytestmark` in any other way (a second assignment, `+=`, a tuple or starred target, `del`, an assignment inside an `if`, a loop or a function, an attribute `X.pytestmark`, an import, an `except … as` or a `match` capture under that name) or gives it a value that is not markers (a name, another call, a comprehension) is an error that names the file; it is never read as carrying no marker. Such a file runs nowhere and must be listed. The marker expression is the last `-m` among `PYTEST_ADDOPTS` and then the command's own arguments, as pytest reads them. `PYTEST_ADDOPTS` is the value nearest the command: in front of the command, else the step's `env`, else the job's, else the workflow's. The check reads `not <marker>` and several of them joined by `and`. Any other expression is an error, and so is a `PYTEST_ADDOPTS` that is not one value on the key's own line, or that a script sets in another way.
- **Node.** The file must be at or below a path given as an argument to a command that starts with `node` and has `--test`, or held in a variable given to it. The check reads a variable from every array assignment to it and from the `find`, `printf`, `echo` and `ls` commands of every `mapfile` or `$( )` that fills it, and from the variable or the `$( )` that a `mapfile <<<` reads, in the same step; of a `find` it reads the directories before the first option. A path any other command in the step names does not count, and neither does the value of a `node` option or the target of a redirection.
- **Run by hand.** `manual_tests` in `.github/ci/policy.json` maps a directory, an exact file or an exact pytest node ID under `tests/` to its reason. The reason says why no job runs it and gives, in backticks, the `pytest`, `npm` or `node` command that runs it by hand. An entry without that command, an entry that matches no test file, and an entry with a file that a job does run are errors. A listed file fails the check when it gains a plain `def test_…` function or a `Test*` class that the jobs run, or when the jobs stop deselecting its marker; Limits names the tests this misses, and the node check below finds them. The by-hand command is a format check only: nothing runs it or proves it runs the file. The real control on the list is that `.github/` is a protected path, so every change to it needs the owner. The list holds the macOS checks that the rule under [Deployment scenarios](#deployment-scenarios) keeps off the Linux and Windows runners: `tests/client/macos`, `tests/scenarios/nightly_macos`, six files in `tests/system` and `tests/scenarios/nightly` whose every test carries the `macos` marker, and one single test in a file whose other tests a job runs. Nothing records when a listed file was last run by hand.
- **Tests every job deselects.** A file that a job runs can still hold tests that run nowhere: one marked test, or one marked parameter. `python -m scripts.ci.deselected_tests`, a step of `3 · Linux UT`, finds them. It takes the `pytest` commands that the check above reads from the workflows and has pytest itself collect each one, with the command's own paths, `--ignore`, `--ignore-glob`, `-m`, `-k`, `--deselect` and `TEAMUP_SCENARIOS`. Commands that differ only in their paths are collected together. A command that loads `scripts.ci.windows_pytest` does not select the tests listed in `windows_exclusions.pytest`, so a listed test that Linux deselects runs nowhere. A test that at least one command deselects and no command selects runs nowhere, and must be listed in `manual_tests`: under a file or directory entry, or by its exact node ID, parameter included. A node ID entry needs a reason and a by-hand command like any other entry, and its reason says why the test cannot run in a job. The step also fails for a node ID entry that a job selects or that no command collects, for any test under a file or directory entry that a job selects, and when a collection fails. It collects on Linux only and runs no test, so it does not see a test that skips itself on every runner, one whose module skips itself or is not defined on Linux, or what another plugin or environment variable leaves out, such as the nightly Windows exclusions in `TEAMUP_SCENARIO_EXCLUDE`. A listed exclusion that a Linux job selects needs no entry here: [Pull request Windows coverage](#pull-request-windows-coverage) checks it.
- **Unreadable commands.** Where the check can tell that it does not understand a command, it fails with an error that names the workflow and the job, and nothing that job runs counts until the command is rewritten. For a `pytestmark` it cannot read, the error names the test file. It does not guess. The errors are: words it does not know before `pytest`; a `-m` expression other than `not <marker>` terms joined by `and`; a `PYTEST_ADDOPTS` it cannot read; an ignored path or glob written with a variable or with an empty, `.` or `..` segment, which includes one from the file system root; a `${{ }}` expression among the arguments of a test command; a here-document in a step that names `pytest` or `node --test`; a line break in a `run:` block that the check would read otherwise than YAML and the shell do; and quoting that does not close. The line breaks it refuses are: in a folded block (`>`) an empty line between two lines, and a line indented deeper than the first, both of which end a command there; a line that starts with `#` right after a backslash that continues a word; and an indentation number after `|` or `>`. That error also names the line. It is raised only when the block contains `pytest`, `PYTEST_ADDOPTS`, `--test` or `tests/`, also when a line break or quotes split the word: any other step can neither make a file count nor change what pytest leaves out. Two forms run tests that the check does not count, so it reports their files as unrun: write `pytest tests/x` rather than `pytest -- tests/x`, and fill a variable with `mapfile` rather than `node --test $(find …)`.
- **Limits.** The file check reads commands as text. It does not run anything and it does not evaluate the shell. It does not see what these leave out: `-k`, `--deselect` (written out, passed in a variable, or added by a plugin, as `scripts.ci.windows_pytest` adds the listed exclusions), `-o` overrides, `-p no:python`, options that pytest takes from a configuration file, `--test-name-pattern` for Node, a marker applied through `pytest.param` or a `conftest.py` hook, a marker written in another form than `<name>.mark.x` or `mark.x` (through an alias such as `m = pytest.mark`), a `pytestmark` that a `Test*` class inherits from a base class or that is set through `setattr` or `globals()` or brought in by `from x import *`, and a skip inside a test. A `unittest.TestCase` subclass not named `Test*` is not read, so a file whose only tests are its methods reads as unmarked even when every one is marked; so does a file whose only tests are defined under an `if`, and a test file that is not UTF-8 or that Python cannot parse. In the other direction, `<name>.mark.x` is read as a marker whatever `<name>` is, so a file may be reported as unrun because of an attribute that is no pytest marker. A file with some tests deselected counts as run: `tests/scenarios/nightly/test_ns26_desktop_renderer.py` has one `macos` test among tests a job runs, and this check counts the file, not the test; the node check above requires the test to be listed. It does not see that a command never runs, runs somewhere else, or has its result ignored: a job or step `if:` that is false only at run time (the nightly deployment lane runs only when it is enabled) or is written in a form other than `false` and `${{ false }}` (`'false'`, `"if": false`, `if : false`, `False`, `0`, `${{ !true }}`), a `push` trigger limited to a branch that never exists, shell control flow (an `if`, a function, `&&` or `||`, an `exit` before the command), a `cd` before the command, a `working-directory` on the step or in the job's defaults, and a failure the step ignores, whether by the shell or by `continue-on-error`. It does not read a test command inside a script file, an `npm` script or `bash -c "…"`, or one spelled `py.test`; the files such a command runs must be named in a step. A Node script that runs tests itself is read only when its command carries `--test`, which `scripts/ci/node_tests.mjs` requires: the paths in that command then count like those of `node --test`. Without `--test` the check does not see the command. It reads `TEAMUP_SCENARIOS` anywhere in the job's text, so a value set on one step counts for every step of the job; it reads no other environment variable except `PYTEST_ADDOPTS`. For Node it counts every test file below a directory that the discovery command searches, whatever its `-name` tests or a later filter keep, and it counts what a variable was filled with even when a later line empties it. It accepts a listed file though a job runs one of its tests when that test is nested under a conditional, is a method of a `unittest.TestCase` subclass not named `Test*`, is imported with `from x import *`, or is bound by assignment. It does not count a workflow whose event keys under `on` are indented by other than two spaces or are items of a list written one per line, and reports the files only that workflow runs as unrun. It finds test files by name only, so a Python test in a file with another name is invisible to it and to pytest. On Windows, `scripts/ci/check.py --full` loads `scripts.ci.windows_pytest` in every test suite, as the Windows jobs do, so it leaves out the same listed exclusions; it does not run them separately. Whether Windows covers each pytest node that Linux ran is the separate rule under [Pull request Windows coverage](#pull-request-windows-coverage).

A Python test file that a Linux layer 3 job newly runs falls under that Windows rule at once: each of its tests needs a Windows result or an exact `windows_exclusions.pytest` entry in the same change. A file whose module cannot be imported on Windows, for example one that imports `fcntl`, stays out of the Windows job's path, because a collection error fails the job even when every one of its tests is listed.

## The `ci-data` branch

The `scripts/ci/results.py publish` command writes to the branch through the GitHub Contents API, without using `git push`.

```text
data/nightly.jsonl     # One complete summary per nightly run
data/weekly.jsonl      # One line per weekly run
data/repo.jsonl        # One line of repository statistics per day (see below)
data/releases.jsonl    # One line per release {"tag","version","kind","sha","published_at","prs":[...]}
data/ci.jsonl          # One line of CI health statistics per day (see below)
releases/v1.json       # Public Client and Server release feed
index.html  repo.html  performance.html  agents.html  assets/*   # Synced from dashboards/site/
```

Example repository statistics record

```json
{"date": "2026-11-25", "collected_at": "...", "stars": 3, "watchers": 2, "forks": 0,
 "open_issues": 4, "open_prs": 6, "issues_opened_1d": 1, "issues_closed_1d": 0,
 "prs_opened_1d": 2, "prs_merged_1d": 1, "release_downloads_total": 0,
 "clones_14d": null, "unique_cloners_14d": null, "views_14d": null, "unique_visitors_14d": null,
 "latest_release": "v0.1.1", "latest_release_at": "...", "days_since_release": 0.4}
```

The CI health record comes from `scripts/ci/ci_stats.py`. Each of `pr_checks`, `main_checks`, `gate`, `review`, `nightly`, and `weekly` contains a set of counts for workflow runs created that day.

```json
{"date": "2026-11-25", "collected_at": "...",
 "pr_checks": {"runs": 12, "success": 9, "failure": 2, "no_verdict": 1, "first_attempt_success": 8, "pass_rate": 81.8},
 "main_checks": {...}, "gate": {...}, "review": {...}, "nightly": {...}, "weekly": {...},
 "prs_merged": 3, "median_hours_to_merge": 5.2, "freeze_open": 0}
```

The `success` count includes passing runs. The `failure` count includes the `failure`, `timed_out`, and `startup_failure` conclusions. The `no_verdict` count includes `cancelled` and `skipped`, which are excluded from the pass rate. If no run has a verdict that day, `pass_rate` is `null`.

Write `null` for fields that cannot be read, for example when the token lacks access to the traffic endpoint. The dashboard leaves those values blank.

## Versioning

The `scripts/ci/version.py` script computes the build version. At a `vX.Y.Z` tag the version is `X.Y.Z`. After the tag, the development version is `X.Y.(Z+1).devN`, where N counts the commits along the first-parent chain. For example, the PEP 440 ordering is `0.0.1 < 0.0.2.dev1 < 0.0.2`. Publish `vX.Y.(Z+1)` when nightly passes and N > 0. Publish `vX.(Y+1).0` when weekly passes and there has been a merge since the last `vX.Y.0` tag.

The Client and Server write their versions to their respective Python package metadata at build time. A build from a Git checkout uses the closest stable tag on the build revision's first-parent chain. Use `python3 -m scripts.ci.version --local --sha <revision>` to compute the same version for a specific revision. Source trees without Git history can carry a `TEAMUP-VERSION` file at the repository root. If that file is absent, CI can supply the computed version via `TEAMUP_VERSION` at build time. Builds with no version have `0.0.0+unknown` in package metadata and report an unknown version at runtime. Source distributions and wheels retain their build versions.

## Public release feed (schema 1)

Release CI owns [`releases/v1.json`](https://jianyu010.github.io/TeamUp/releases/v1.json) on the existing GitHub Pages site. The desktop update checker and the host-side Server updater use the feed without TeamUp or GitHub credentials. Both channel keys and both product keys are always present. A product array is empty when no build has been published to that channel.

```json
{
  "schema_version": 1,
  "channels": {
    "stable": {
      "client": [
        {
          "version": "0.4.0",
          "commit": "1111111111111111111111111111111111111111",
          "platform": "macos",
          "architecture": "arm64",
          "url": "https://github.com/Jianyu010/TeamUp/releases/download/v0.4.0/TeamUp-0.4.0-macos-arm64.zip",
          "sha256": "2222222222222222222222222222222222222222222222222222222222222222",
          "size_bytes": 12345,
          "release_notes_url": "https://github.com/Jianyu010/TeamUp/releases/tag/v0.4.0"
        }
      ],
      "server": []
    },
    "development": {"client": [], "server": []}
  }
}
```

- Each product array contains at most one artifact for each `(platform, architecture)` target, sorted lexically by platform and architecture. The initial Client targets are macOS `arm64` and `x86_64`. The initial Server targets are Linux `arm64` and `x86_64`. Architecture `any` is reserved for a future portable package.
- Versions use the canonical TeamUp subset of PEP 440, `X.Y.Z` for final builds and `X.Y.Z.devN` for development builds. Components are compared as integers, `N` is positive, and every component is at most 2⁵³ − 1 for desktop consumers. A final version sorts after any development build with the same `X.Y.Z`. Stable consumers use `stable`. Preview consumers compare matching entries from both channels. Release CI advances each channel, product, and target independently.
- `commit` is the full lowercase Git commit SHA named by the GitHub release tag `v<version>`. `url` is the public GitHub Release download for the specific artifact. `release_notes_url` is the public page for the same tag. `sha256` is the lowercase hexadecimal SHA-256 of the downloaded bytes and `size_bytes` is their positive byte count.
- Client download names follow `TeamUp-<version>-macos-<arch>.zip`, where the macOS filename uses `arm64` or `x64`. Server download names follow `teamup-server-<version>-linux-<architecture>.tar.gz`.
- Draft releases and notes-only releases have no feed entries. A development tag is eligible only after an explicit publish request and must be a GitHub prerelease. A final tag must be a GitHub final release. Release automation can call the same publisher after its checks pass and an artifact has been uploaded. The existing tag and notes jobs remain independent of feed publication.
- The publisher resolves the release tag to a commit reachable from `main` and checks the canonical package name, GitHub asset state, size and digest, and the digest supplied by the trusted build handoff. Supplying the expected SHA-256 approves those exact artifact bytes for publication. It downloads the asset anonymously, verifies its actual size and digest and checks package identity before touching `ci-data`. Client packages contain the TeamUp application executable, bundle `Info.plist`, `app.asar`, bundled Python and runtime entry points. The runtime `build.json` must identify the version, architecture and full source commit resolved from the release tag. Server packages use gzip tar archives up to 256 MiB, beginning with a regular `manifest.json` of at most 4096 bytes. The manifest specifies schema version 1, version, commit, platform, architecture, the target CPython `python` major.minor (3.14 for published pilot bundles), and `server_wheel`. The archive contains up to 256 regular wheels under `wheelhouse/`, including the named Server wheel, with at most 768 MiB of expanded wheel data. The publisher checks these bounds, the bundle structure and manifest identity. When the Server declares a `teamup-core` dependency, the wheelhouse must include exactly one core wheel. Its filename and distribution metadata must match the release version, including development suffixes. Package assembly, feed publication and the update worker enforce this before installation. Earlier Server wheels without the dependency remain supported. The matching Server wheel must declare the console script `teamup-server = teamup_server.main:main`. Each wheel must advertise a filename and embedded compatibility tag for the target CPython ABI and Linux architecture. The build handoff supplies the expected digest after the target wheelhouse is validated for offline installation. Publishers retain advertised assets and their tags. A rebuild with different bytes requires a new version.
- The macOS pilot feed advertises ad hoc signed packages for manual download and installation. Developer ID signing and automatic installation follow the signed distribution policy. The Server updater uses this feed to resolve a pinned version, commit, target and digest, and verifies the size, digest and bundle identity again before staging.
- The writer updates the one feed file through the `ci-data` non-forced commit path. A retry re-reads the current feed and applies the update to the winning branch state. Older versions leave the current slot intact. Identical retries are idempotent. A conflicting identity at the same version or corrupt prior feed fails the publication. The publisher checks the anonymous Pages response against the current `ci-data` feed and requests a Pages build when it is stale or missing. Success requires the public response to match within the 15-minute deployment wait, which allows for GitHub Pages caching. A failed build request or wait can leave a verified update on the branch awaiting deployment. An identical rerun reconciles Pages without rewriting the branch.

## Hosted-runner rollout

See [TeamUp Actions runner cutover](hosted-runner-cutover.md) for the trust boundary and rollout order. The eleven CI check names and the `merge-gate` status remain stable. The Weekly workflow publishes the existing schema 1 summary. Its report combines two separate artifacts, the real-agent `agents.json` and the model-free `perf.json`. A missing artifact or failed lane fails the weekly verdict. A successful lane's artifact can be reused when GitHub reruns only the failed lane. The private model worker owns weekly real-agent execution, review payloads, and model suggestions for issue labels. Public workflows remain responsible for publishing reviews, labels, and verdicts.

### Weekly agent collection

The public collector dispatches once and polls only the returned private run.
If that run remains queued for 15 minutes without an observed start, the
collector fails with `queued_timeout`. A run observed in progress keeps the
existing 105-minute total collection budget. Its timeout is `running_timeout`.
Other collection failures use `collection_error`. A queue timeout does not
prove a runner is offline or that a scenario failed.

On `queued_timeout` only, the collector requests cancellation once for the
private weekly run returned by its own dispatch. This can race a start or
fail, so the verdict stays red regardless of the cancellation response.
There is no automatic retry of cancellation or dispatch. Check the private
queue and restore capacity before rerunning the failed public lane. The
new attempt requires its own matching result. Other private runs are untouched.

The collector passes only these reason codes through the `agent_failure` job
output. The report uses `TEAMUP_WEEKLY_AGENT_FAILURE` only to explain a missing
`agents.json` on a failed weekly lane. Missing or unknown values retain the
generic error. No diagnostic supplies evidence, changes the required cases,
or allows a release. The verification of successful artifacts is unchanged.

## Local contributor checks

From a frozen workspace, run `uv run --no-sync python -m scripts.ci.check`.
The default runs Ruff, mypy and the boundary suite. `--full` adds the
model-free PR pytest suites. Each command stops on failure and returns its
exit code. Hosted workflow, secret scanning and dependency checks remain authoritative.
