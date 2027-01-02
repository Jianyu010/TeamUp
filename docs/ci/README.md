# CI, automated merges, and releases

TeamUp uses the merge gate to merge changes into `main` automatically. Only the repository owner (`Jianyu010`) can merge manually. The [shared CI contract](contract.md) defines the fields, paths, and commands the suites use. The [labeling standard](labeling.md) governs issue and PR labels.

## CI layers

TeamUp follows DigitalMate's naming convention. The job display name is `<layer> · <name>`. Public model-free jobs run on GitHub-hosted `ubuntu-24.04` and `windows-2025` runners.

| Layer | Jobs or checks | When it runs | What happens on failure |
| --- | --- | --- | --- |
| 1 · Routing | The merge gate checks for a missing linked issue, changes to protected paths, deleted tests, new skip or xfail markers, and changes spanning more than 300 files | Every gate evaluation | Link an issue or wait for the owner to review and apply `ready` |
| 2 · Static checks | `2 · Lint` (ruff) and `2 · Architecture` (dependency direction) | Every push, including draft PRs | The gate blocks the merge |
| 3 · Tests and review | the five `3 · Linux UT` jobs (component, CI, operations, WSL desktop and Node unit tests), `3 · Linux Coverage`, `3 · Linux ST`, `3 · Linux ST · Chats`, `3 · Linux ST · Identity` and `3 · Linux ST · Messages and Joining` (cross-process and MCP integration), the seven `3 · Linux ST · Workers` jobs, and `3 · AI Review` | After the PR is marked ready for review. The gate dispatches AI Review once CI passes, on a pull request into `main` only | The gate blocks the merge. `3 · Review Findings` fails when a P0 or P1 finding remains unresolved or a P2 finding goes unanswered |
| 4 · End-to-end | `4 · Nightly` (model-free scenarios and performance tests), `4 · Weekly Real Agents`, `4 · Weekly Performance`, `4 · Weekly Windows Performance` and `4 · Weekly Report` | On a schedule for `main` | A nightly failure freezes `main`. A weekly failure opens a `weekly-failure` issue and blocks the minor release |
| 5 · Merge | `5 · Merge Gate` (the `merge-gate` status) and `5 · Merge` | When checks finish, labels change, or the 15-minute scan runs | The PR stays in the queue |

Draft PRs run only layer 2, leaving the unit test, system test, and review slots available. Marking a PR ready for review reruns `CI` and starts layer 3.

### Additional checks in layers 1–3

All checks below are enabled and follow this contract. Checks marked required appear in `.github/ci/policy.json`. The job names, commands, and failure labels in this table are binding.

| Job | Layer | Runner | Command or decision rule | Required | Failure label | Status |
| --- | --- | --- | --- | --- | --- | --- |
| `1 · PR Routing` | 1 | Commit status written by the hosted merge gate | Reports whether the PR can proceed automatically or needs owner review | No, reports only | – | Enabled |
| `1 · Protected Changes` | 1 | Same as above | Fails for changes to protected paths, deleted tests, or new skip or xfail markers. The owner can clear it with `ready` | No, reports only | – | Enabled |
| `1 · Automation Limits` | 1 | Same as above | Fails if the PR changes 300 files or more or, on a pull request into `main`, has exhausted its review reruns | No, reports only | – | Enabled |
| `1 · Linked Issue` | 1 | Same as above | Fails if the title or body lacks a reference to an issue in this repository (`#N` or `Jianyu010/TeamUp#N`). References to PRs do not count. The gate blocks the merge unless the owner applies `ready` | No, enforced by the gate | – | Enabled |
| `3 · Review Findings` | 3 | Same as above | Fails if any P0 or P1 finding remains unresolved or any P2 finding goes unanswered, as described under AI review findings below. Stays pending until the current head has been reviewed. On a pull request into another branch it neither starts nor waits for the review, and says that the review takes place on the pull request into `main` | No, enforced by the gate | – | Enabled |
| `2 · Type Check` | 2 | `ubuntu-24.04` | `uv run --no-sync mypy` uses `[tool.mypy]` in the root `pyproject.toml` and covers `server/src`, `client/shared/src`, and `plugin/mcp/src` | Yes | `gate/type-check-failed` | Enabled |
| `2 · Secrets` | 2 | `ubuntu-24.04` | `gitleaks dir . --config .gitleaks.toml --redact --exit-code 1` | Yes | `gate/secrets-failed` | Enabled |
| `2 · Workflow Lint` | 2 | `ubuntu-24.04` | `actionlint -config-file .github/actionlint.yaml` (lists self-hosted runner labels) and `zizmor --offline .github/workflows` (uses `.github/zizmor.yml`) | Yes | `gate/workflow-lint-failed` | Enabled |
| `2 · Dependencies` | 2 | `ubuntu-24.04` | `uv lock --check` verifies that `uv.lock` agrees with each `pyproject.toml`, using the committed package sources. `pip-audit` reports vulnerabilities in the job summary without failing the job | Yes, lockfile check only | `gate/dependencies-failed` | Enabled |
| `3 · Contract` | 3 | `ubuntu-24.04` | `uv run --no-sync pytest -q tests/contract` checks HTTP APIs, SSE events, and MCP tool schemas against the snapshots in `tests/contract/golden/`. The same job runs `python tests/contract/backend_parity/run_matrix.py --release` and requires all 35 gate tests on TeamUp Native: 16 transport cases, 3 ordering cases and the positive and negative nodes of 8 release scenarios. The runner, its witnesses and its validation tests are protected paths | Yes | `gate/contract-failed` | Enabled |
| `3 · Install` | 3 | `ubuntu-24.04` | `uv run --no-sync pytest -q tests/install` builds wheels for all three packages, installs them in a fresh virtual environment, and checks their CLI entry points | Yes | `gate/install-failed` | Enabled |
| `3 · Linux UT · Server` | 3 | `ubuntu-24.04` | Server unit tests outside Server Core and the top-level `test_member_*.py` files in `tests/server/src/teamup_server/` | Yes | `gate/linux-ut-server-failed` | Enabled |
| `3 · Linux UT · Server Core` | 3 | `ubuntu-24.04` | The 13 files listed under [Linux unit tests](#linux-unit-tests) | Yes | `gate/linux-ut-server-core-failed` | Enabled |
| `3 · Linux UT · Client` | 3 | `ubuntu-24.04` | `python -m pytest -p scripts.ci.pytest_outcomes` with `--cov`: `tests/client/shared` | Yes | `gate/linux-ut-client-failed` | Enabled |
| `3 · Linux UT · Operations` | 3 | `ubuntu-24.04` | `python -m pytest -p scripts.ci.pytest_outcomes` with `--cov`: `tests/scripts/ops` | Yes | `gate/linux-ut-operations-failed` | Enabled |
| `3 · Linux UT` | 3 | `ubuntu-24.04` | `python -m pytest -p scripts.ci.pytest_outcomes` with `--cov`: `tests/server/src/teamup_server/test_member_*.py tests/scripts tests/client/windows-wsl --ignore-glob='tests/scripts/ops/*'`, then `node --test` on the Node tests under `tests/client/windows-wsl/desktop/`, `tests/client/windows/desktop/`, `tests/dashboards/` and `tests/server/` | Yes | `gate/linux-ut-failed` | Enabled |
| `3 · Linux Coverage` | 3 | `ubuntu-24.04` | `python -m scripts.ci.linux_coverage` combines the coverage files of the five unit jobs and enforces `fail_under` in `[tool.coverage.report]` in the root `pyproject.toml` (currently 48%), by the rule in [contract.md](contract.md#linux-unit-coverage). Skipped only on drafts and in cancelled runs | Yes | `gate/linux-coverage-failed` | Enabled |
| `3 · Linux ST` | 3 | `ubuntu-24.04` | `python -m pytest -q tests/integration tests/plugin/mcp --ignore-glob='tests/integration/test_worker_*'`, excluding `tests/integration/test_own_chat_mark*`, the eight files of `3 · Linux ST · Identity` and the files of `3 · Linux ST · Messages and Joining`, with `--durations=0` | Yes | `gate/linux-st-failed` | Enabled |
| `3 · Linux ST · Messages and Joining` | 3 | `ubuntu-24.04` | `test_message_controls.py`, `test_next_step_in_every_answer.py`, `test_joining_*` and `test_dsh_status.py` under `tests/integration`, with `--durations=0` | Yes | `gate/linux-st-messages-joining-failed` | Enabled |
| `3 · Linux ST · Identity` | 3 | `ubuntu-24.04` | `test_dsh_chat_identity.py`, `test_remote_workers.py`, `test_antigravity_wake.py`, `test_adapter_source.py`, `test_dsh_identity_source.py`, `test_wake_readiness.py`, `test_wake.py` and `test_codex_wake.py` under `tests/integration`, with `--durations=0` | Yes | `gate/linux-st-identity-failed` | Enabled |
| `3 · Linux ST · Chats` | 3 | `ubuntu-24.04` | `tests/integration/test_own_chat_mark*` with `--durations=0` | Yes | `gate/linux-st-chats-failed` | Enabled |
| `3 · Linux ST · Workers` | 3 | `ubuntu-24.04` | Remaining `tests/integration/test_worker_*` paths after Recovery, Local Errors, Lifecycle, Mentions, Answers and Notices | Yes | `gate/linux-st-workers-failed` | Enabled |
| `3 · Linux ST · Workers · Mentions` | 3 | `ubuntu-24.04` | `test_worker_early_mentions.py` | Yes | `gate/linux-st-workers-mentions-failed` | Enabled |
| `3 · Linux ST · Workers · Answers` | 3 | `ubuntu-24.04` | `test_worker_finished_answer.py` | Yes | `gate/linux-st-workers-answers-failed` | Enabled |
| `3 · Linux ST · Workers · Local Errors` | 3 | `ubuntu-24.04` | `test_worker_local_read_error.py` | Yes | `gate/linux-st-workers-local-errors-failed` | Enabled |
| `3 · Linux ST · Workers · Recovery` | 3 | `ubuntu-24.04` | `test_worker_notice_recovery.py` | Yes | `gate/linux-st-workers-recovery-failed` | Enabled |
| `3 · Linux ST · Workers · Lifecycle` | 3 | `ubuntu-24.04` | `test_worker_approval.py`, `test_worker_client_loss.py`, `test_worker_interruption_notices.py`, `test_worker_launch_outage.py`, `test_worker_sharing.py` | Yes | `gate/linux-st-workers-lifecycle-failed` | Enabled |
| `3 · Linux ST · Workers · Notices` | 3 | `ubuntu-24.04` | `test_worker_first_turn_permission.py`, `test_worker_open_notice.py`, `test_worker_turn_outage.py` | Yes | `gate/linux-st-workers-notices-failed` | Enabled |
| `3 · Linux ST · Console` | 3 | `ubuntu-24.04` | `uv run --no-sync pytest -q tests/system/test_console_*.py` runs the Console against a real Server and Client: sign-in, revoked sessions, recovery, room reads and tasks | Yes | `gate/linux-st-console-failed` | Enabled |
| `3 · Linux ST · 跨组件` | 3 | `ubuntu-24.04` | Remaining `tests/system/` files after excluding Console, Move and Personal | Yes | `gate/linux-st-cross-failed` | Enabled |
| `3 · Linux ST · 跨组件 · Move` | 3 | `ubuntu-24.04` | `test_connection_move.py` and `test_credential_server_address.py` | Yes | `gate/linux-st-cross-move-failed` | Enabled |
| `3 · Linux ST · 跨组件 · Personal` | 3 | `ubuntu-24.04` | `test_personal_*.py` and `test_rejected_session_member.py` | Yes | `gate/linux-st-cross-personal-failed` | Enabled |
| `3 · System test results` | 3 | `ubuntu-24.04` | Requires all three Linux cross-component jobs, the Windows cross-component job, all six Windows integration jobs and Linux ST · Chats to pass in this run | Yes | `gate/system-test-results-failed` | Enabled |
| `3 · Windows UT · Server Members` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/server/src/teamup_server/test_member_*` | Yes | `gate/windows-ut-server-members-failed` | Enabled |
| `3 · Windows UT · Server` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: all of `tests/server` outside Members and Core | Yes | `gate/windows-ut-server-failed` | Enabled |
| `3 · Windows UT · Server Core` | 3 | `windows-2025` | Eleven fixed files listed below, including their listed exclusions in the second step | Yes | `gate/windows-ut-server-core-failed` | Enabled |
| `3 · Windows UT · Client` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/client/shared` | Yes | `gate/windows-ut-client-failed` | Enabled |
| `3 · Windows UT` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/scripts/ci tests/scripts/ops/test_check_windows_migration.py tests/scripts/ops/test_dispatch_backup.py tests/scripts/ops/test_restore_backup.py tests/scripts/ops/test_restore_ledger.py tests/scripts/ops/test_snapshot_sqlite.py` | Yes | `gate/windows-ut-failed` | Enabled |
| `3 · Windows ST` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/integration tests/plugin/mcp` except the files in `ST · Identity`, `ST · Origins`, `ST · Chats`, `ST · Joining` and `ST · Next Step` | Yes | `gate/windows-st-failed` | Enabled |
| `3 · Windows ST · Next Step` | 3 | `windows-2025` | `tests/integration/test_next_step_in_every_answer.py`, including a separate run of listed exclusions | Yes | `gate/windows-st-next-step-failed` | Enabled |
| `3 · Windows ST · Identity` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/integration/test_dsh_*` | Yes | `gate/windows-st-identity-failed` | Enabled |
| `3 · Windows ST · Origins` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/integration/test_member_origin_*` | Yes | `gate/windows-st-origins-failed` | Enabled |
| `3 · Windows ST · Chats` | 3 | `windows-2025` | `tests/integration/test_own_chat_mark*`, including a separate run of listed exclusions | Yes | `gate/windows-st-chats-failed` | Enabled |
| `3 · Windows ST · Joining` | 3 | `windows-2025` | `tests/integration/test_joining_*`, `tests/integration/test_message_controls.py` and `tests/integration/test_worker_*`, including a separate run of listed exclusions | Yes | `gate/windows-st-joining-failed` | Enabled |
| `3 · Windows ST · Console` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/system/test_console_*.py` | Yes | `gate/windows-st-console-failed` | Enabled |
| `3 · Windows ST · 跨组件` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/system --ignore-glob='tests/system/test_console_*.py'` | Yes | `gate/windows-st-cross-failed` | Enabled |
| `3 · Windows Contract` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/contract`, then `python tests/contract/backend_parity/run_matrix.py --release`, which must pass in full | Yes | `gate/windows-contract-failed` | Enabled |
| `3 · Windows Install` | 3 | `windows-2025` | `python -m pytest -p scripts.ci.pytest_outcomes` with the `windows_exclusions.pytest` IDs deselected, then the excluded IDs in a separate non-failing step: `tests/install` | Yes | `gate/windows-install-failed` | Enabled |
| `3 · Windows JavaScript` | 3 | `windows-2025` | Focused `node --test` set: shared desktop, Client Console, harnesses and the three Windows desktops (native, WSL, MCP) | Yes | `gate/windows-javascript-failed` | Enabled |
| `3 · Windows Coverage` | 3 | `ubuntu-24.04` | `python3 -m scripts.ci.windows_pytest coverage` compares every Linux and Windows layer 3 outcome file by the rule in [contract.md](contract.md#pull-request-windows-coverage). Ends `skipped` when an upstream job was cancelled or skipped | Yes | `gate/windows-coverage-failed` | Enabled |

The four layer 2 checks above also run on drafts. Layer 3 starts only once a PR is marked ready for review. The gate writes the three layer 1 statuses without running PR code. Branch protection uses only `merge-gate` for the merge decision.

Protected paths and required checks are listed in [`.github/ci/policy.json`](../../.github/ci/policy.json), which is itself protected.

### Linux unit tests

Five jobs share the Linux unit tests. Server keeps its 30-minute limit (#1089).
Server Core and Operations have 20 minutes each. The other two have 15 minutes.
Split work when a job nears its limit.

Under `tests/server/src/teamup_server/`, `3 · Linux UT` runs the direct
`test_member_*.py` matches. Server Core runs these measured files from the same directory.

- `test_admin_console.py`
- `test_admin_server_updates.py`
- `test_archived_roster_roles.py`
- `test_child_rooms.py`
- `test_console_server.py`
- `test_contract.py`
- `test_direct_messages.py`
- `test_disabled_account_cleanup.py`
- `test_dm_retention.py`
- `test_event_stream_authorization.py`
- `test_health_check.py`
- `test_health_signs.py`
- `test_held_connection.py`

Server takes every other test under `tests/server/`, including new files.
Server, Server Core, Mentions and Answers print pytest durations for future comparisons.

`3 · Linux UT · Client` runs `tests/client/shared/`. `3 · Linux UT · Operations` runs `tests/scripts/ops/`, whose server update tests took most of the step that `3 · Linux UT` ran until its job was cancelled at the 15-minute limit after all tests had passed (#1089). Its share of that step's slowest run is about ten minutes, so its 20-minute limit is more than one and a half times that. `3 · Linux UT` also runs the rest of `tests/scripts/` and `tests/client/windows-wsl/` and, in a second step, `node --test` on the Node tests under `tests/client/windows-wsl/desktop/`, `tests/client/windows/desktop/`, `tests/dashboards/` and `tests/server/`. `test_linux_coverage.py` fails when a unit test file is in two of these jobs or in none.

The Linux worker jobs split the top-level `tests/integration/test_worker_*` paths (#1045). Recovery, Local Errors, Lifecycle, Mentions, Answers and Notices run only the exact files listed above. Bash removes those eleven paths with `GLOBIGNORE` before passing all remaining matches to Workers, including future files and directories. A worker file in an unrelated subdirectory stays in Linux ST. `3 · Linux ST` runs the remaining integration tests and all of `tests/plugin/mcp/`. Each job has a 20-minute limit and uploads its own outcomes for Windows coverage. On each platform, `ST · Console` runs `tests/system/test_console_*.py`. Windows runs the other system tests in one cross-component job. Linux splits them across Move, Personal and the remaining files (#992). `test_system_jobs.py` checks that each system test file runs exactly once per platform. The WSL launcher and bridge run inside WSL, which is Linux, so a Linux job is their lane. CI deselects macOS-specific tests on Linux. Run the macOS console and shared UI Node tests locally with `npm --prefix client/macos/desktop test`, and the macOS launcher tests with `pytest tests/client/macos`.

Every test file either runs in a job or is listed in `manual_tests` in `policy.json` with the reason no job runs it and the command that runs it by hand. The list holds the macOS checks, including six files inside job paths whose every test carries the `macos` marker and one single test in a file whose other tests run. A check in `3 · Linux UT` and `3 · Windows UT` fails when a new test file is in neither, and a step of `3 · Linux UT` fails when every job deselects a test that is not listed. See [Test files no job runs](contract.md#test-files-no-job-runs).

## Merge rules

- Branch protection on `main` requires a PR and a passing `merge-gate` status. Administrators are exempt, so the owner can merge manually.
- `merge-gate` passes only when all of the following are true.
  - The PR is ready for review.
  - The PR has no `pr/hold` label.
  - All required checks pass.
  - The current head passes its applicable review route (collaborator review or the fork policy below), or a maintainer has applied `ready`. The automatic review applies only to pull requests into `main`.
  - The PR links at least one issue. Editing the title or body triggers another evaluation. Removing the reference puts the gate back in pending.
  - No layer 1 routing check blocks the PR.
- The hosted merge worker uses the `TEAMUP_MERGE_TOKEN` repository secret when configured and merges one PR at a time.
- Outside PRs require `ready` except for [eligible public guides](contract.md#automatic-fork-merges). The collaborator asset exemption never authorizes a fork merge. Only users with the admin or maintain role can add `ready`. Pushing new commits automatically removes the label.
- `pr/hold` blocks the PR until the label is removed.

### AI review findings

The reviewer assigns a severity to each finding. `critical` maps to P0, `high` to P1, and `medium` to P2. The gate reads the review findings ledger and publishes the `3 · Review Findings` commit status.

- **Fix P0 and P1 findings.** A finding counts as addressed once the reviewer confirms the fix (`fixed`) or accepts the author's explanation (`answered`) in a later round. Author replies and resolved threads alone do not clear these findings. After the fix is pushed, the reviewer checks it in the next round.
- **Respond to P2 findings.** The PR author or owner can reply in the finding's thread with the fix or the reason for keeping the current behavior, mark the thread resolved, or post a reply starting with `F<n>: ...` in the PR conversation. Findings the reviewer marks as fixed also count as addressed.
- While any required fixes or responses are outstanding, `3 · Review Findings` fails and `merge-gate` stays pending. The gate reports the outstanding findings.
- The reviewer skips P0 and P1 findings whose threads were marked resolved before they were fixed. Only the owner can clear those findings by reviewing the PR and applying `ready`.
- **A green `3 · Review Findings` on an outside (fork) PR is not evidence of a review.** The gate requests no OpenCode review there and does not read one that a maintainer started by hand; the PR conversation shows whether there is one. Commit statuses have no neutral state, so the status is `success` and its description starts with "No OpenCode review ran". What may merge does not depend on it: an outside PR needs `ready` or the [automatic guide route](contract.md#automatic-fork-merges).

#### Where the automatic review runs

The automatic review runs once, on the pull request into `main`. For a pull request into any other branch the gate neither starts it nor waits for it.

A review run belongs to the pull request number and exact head commit in its name, `OpenCode review of #<number> at <sha>`. The gate uses that pair to decide whether to start a review, count attempts, select a run to retry and verify who posted the review. The review failure label uses the same pair. A run missing either identifier cannot establish a verdict.

While two open pull requests share a head, the commit status stays pending and the gate starts or retries neither review. Once only one remains open, its usual eligibility rules apply. Runs for the other pull request do not count.

- `3 · Review Findings` says that the review takes place on the pull request into `main`.
- `1 · Automation Limits` does not turn red there because of a missing review. The limit of 300 files stays.
- A green `merge-gate` there is not a review. Its text says that an independent review in the Lab is still required, and nothing merges by itself: `merge.py` handles pull requests into `main` only.
- Protected paths, deleted tests, the linked issue and all required tests count as before.
- When the target changes to `main`, the automatic review is required again for the same commit.
- Nothing changes for pull requests into `main`, for forks, or on the private machine.
- A green result for another target never counts for `main`, on either route. For a pull request into `main` only the gate's three verdicts for `main` count as green; every other text, also an unknown one, counts as not green, when the merger plans and again right before it merges. After the target changes to `main`, `ready` has to be added again; one that is not strictly newer than the change does not count, also before the gate has seen the new target.

### Merge freezes

A failed `CI` push run on `main` or a failed nightly run opens an issue labeled `ci/freeze`.

During a freeze, a PR can merge if it has `ready` or if it fixes an open freeze issue and cites that issue in its title or body using `Refs #N`, `Ref #N`, or `Part of #N`. A fix submitted through the second route still needs a passing gate, and it can proceed without waiting for the owner. Closing keywords such as `Closes`, `Fixes`, and `Resolves` make the PR ineligible for that route because GitHub would close the freeze issue as soon as the PR merged. The merge worker rereads the PR before merging and stops if the reference has been removed or changed to a closing keyword. The freeze issue closes automatically once `main` is green again and nightly passes. A weekly failure only opens a `weekly-failure` issue.

## Runners

GitHub hosts the model-free checks, merge gate, dashboards and release publishing. The [runner cutover](hosted-runner-cutover.md) documents the private model worker's configuration and acceptance checks.

| Runner | Jobs |
| --- | --- |
| Standard GitHub-hosted `ubuntu-24.04` | Static checks, test suites, `4 · Weekly Performance`, nightly performance, merge gate and queue, scheduling, releases, and reporting |
| Standard GitHub-hosted `windows-2025` | Native Windows pytest and JavaScript suites in `pr.yml`, on pull requests, pushes to `main` and manual runs from any branch or fork, plus `4 · Weekly Windows Performance` on `main` |
| Private hp-laptop `ai-review` | OpenCode review and issue label suggestions |
| Private hp-laptop `e2e` | Weekly real-agent scenarios |

The hosted PR jobs use a read-only token and no repository secrets. GitHub may require workflow approval for outside contributors. Model jobs use the local relay at `127.0.0.1:18081`. Their sandboxed runner homes have local tools, and the gateway credential stays with the relay.

### Windows test runs

`pr.yml` runs the native Windows suites beside the Linux layer 3 jobs: on every pull request once it is ready for review, on every push to `main`, and by manual dispatch on any branch, including a contributor's fork. The push to `main` replaces the separate nightly schedule that `windows.yml` used to have. Sixteen independent parallel jobs cover Server Members UT, Server Core UT, the remaining Server UT, Client UT, other unit tests, integration/MCP ST, Identity ST, Origins ST, Chats ST, Joining ST, Next Step ST, Console ST, the remaining cross-component ST, Contract plus the release matrix, Install, and the focused JavaScript set; one failure does not cancel the others. Each Python job has the 30-minute pull request limit from #599: 20 minutes for the main test step, 5 for the step that runs the listed exclusions, and the rest for setup, so a slow main run cannot push the excluded step past the job limit and lose the job's result. The slowest job took 11 minutes in the runs before this limit was set; if one nears 20, split it rather than raise the limit. The JavaScript job has a 30-minute limit. Each job uploads its JUnit XML, console log and pytest outcome files. Both Python steps run with `-v -rfEs --continue-on-collection-errors` and `faulthandler_timeout=300` (`windows_pytest.PYTEST_OPTIONS`) so test names, failures and hangs remain diagnosable.

Windows Server Core runs these files directly under `tests/server/src/teamup_server/` (#1045).

- `test_health_check.py`
- `test_incomplete_ledger.py`
- `test_contract.py`
- `test_console_server.py`
- `test_access_decisions_restore.py`
- `test_direct_messages.py`
- `test_server_accounts.py`
- `test_room_command_preconditions.py`
- `test_room_sync_http.py`
- `test_private_room_purge_batches.py`
- `test_ledger_repair.py`

Server Members takes files and directories directly there beginning with `test_member_`. Server takes everything else under `tests/server/`, including a file with a Core name in another directory. Both steps in each job use the same paths. Windows Coverage requires all three jobs to pass and reads their ordinary and excluded outcomes.

Windows ST splits integration and MCP tests into six required jobs. The first five select these paths directly under `tests/integration/`, including tests in matching directories.

- Identity runs `test_dsh_*`.
- Origins runs `test_member_origin_*`.
- Chats runs `test_own_chat_mark*`.
- Joining runs `test_joining_*`, `test_message_controls.py` and `test_worker_*`.
- Next Step runs `test_next_step_in_every_answer.py`.

The base job takes the remaining integration tests, including `other/test_dsh_extra.py`, and all MCP tests. Both steps of each job use the same selection and report separate outcomes for coverage. On a full run, System test results requires all six jobs, Linux ST · Chats and the four cross-component jobs from that run.

Each Windows pytest job deselects the node IDs listed in `windows_exclusions.pytest` in `.github/ci/policy.json`, then runs the ones it collects in a separate step that cannot fail the job. Every entry gives its reason as `covered-by: <node ID>` or `no-equivalent: <why>`. `3 · Windows Coverage` then checks that Windows covers every test Linux ran, as described in [contract.md](contract.md#pull-request-windows-coverage).

The JavaScript job uses the focused set that runs on Windows: the shared desktop tests, Client Console tests, harness tests, and the tests of the three Windows desktops: native (`tests/client/windows/native-desktop`), over MCP (`tests/client/windows/desktop`) and for WSL (`tests/client/windows-wsl/desktop`). The WSL installer test drives `install-win.ps1` and skips itself on every other platform. It checks that every directory and file exists before running, so a renamed path cannot silently shrink the set. The tests of the MCP and WSL desktops also run in `3 · Linux UT`. Of `tests/client` only the macOS desktop tests are left out; they run by hand, and several cannot pass on Windows because they need `/tmp` or run a shebang script. An earlier version of this page said that `tests/client/**` hangs on Windows. In one run on 2026-12-25, with each Node test file started once and on its own, none hung and each ended within 12 seconds ([#777](https://github.com/Jianyu010/TeamUp/issues/777)). The cause of the earlier hang is not known, and one run cannot rule out a rare one. `3 · Windows Coverage` checks the pytest suites only: the JavaScript set is chosen by directory, and a missing or renamed directory fails the job instead of shrinking the set. Per-test JavaScript coverage is not part of this check.

The Windows jobs and `3 · Windows Coverage` are required, so a red one blocks the merge exactly as a Linux job does. Unlike a [nightly or weekly benchmark](contract.md#windows-benchmarks-are-baselines), a test that times out here is a failure. Each check joined `required_checks` after 30 green first-attempt runs in a row ([#599](https://github.com/Jianyu010/TeamUp/issues/599)). A new Windows job starts with job-level `continue-on-error: true` and stays out of `required_checks` until it has the same record: the merge gate fails a pull request whose CI run fails, even through a job outside `required_checks`, and `test_windows_pytest.py` keeps the two settings together. The Linux layer 3 jobs write outcome files, not JUnit, because `3 · Windows Coverage` reads outcome files.

## Scenario checks and performance

Nightly reports individual Client Console, Admin Console, archive, and task checks on the CI dashboard. The Linux runner also runs the browser checks with pinned Playwright and Chromium. Its [35-minute scenario step](contract.md) reserves the last minute for cleanup. Performance runs only after all scenario processes have exited. The report names a timeout or a failure to verify cleanup. A required failure blocks the nightly verdict while independent checks still report their own results.

`4 · Nightly Windows` and `4 · Nightly Windows Performance` run the same nightly scenario IDs and performance profile on `windows-2025` inside `nightly.yml`, each under the 90-minute limit from #599. Each uploads its own artifact, and the report job requires both: a failed Windows scenario freezes merges exactly as a Linux one does, with no report-only period. Windows benchmarks are recorded as baselines: one that is only too slow warns, while a crash, a wrong answer or missing results still turn the report red. Every benchmark runs in its own process under its own time limit, so one that hangs turns only its own ID red. A scenario Windows cannot run is listed in `windows_exclusions.nightly` with its exact ID, reason and covering test, never as a skip marker. See the [nightly Windows jobs](contract.md#nightly-windows-jobs).

The nightly report records macOS deployment as skipped. The Linux deployment lane runs when enabled. Its tests install genuine wheels built at the tested commit, drive the Admin and Client Console pages, and verify that the maintenance notice precedes the actual Server stop. They also check that the deployment worker restores the previous version and preserves synthetic room history when a candidate fails its live health check. The local test supervisor runs the actual Server subprocess and supplies the worker's start and stop commands. See the [rollout and result requirements](contract.md#deployment-scenarios).

The pressure profiles vary room count, simultaneous posts, idle SSE streams, heartbeats, and task participants. Nightly covers 100 and 300 rooms. Weekly covers 1,000 and 10,000 rooms and runs a synthetic online backup and recovery drill. Real agents run only on the private Linux worker.

Both weekly performance jobs run `python -m tests.scenarios.perf --suite weekly` from the same benchmark registry. Linux has a 65-minute benchmark budget, a 70-minute step and a 90-minute job. The Windows job limit is 130 minutes. They upload `results/weekly/perf.json` as `weekly-perf-<sha>` on Linux and `weekly-perf-windows-<sha>` on Windows. The report waits for both jobs and the real agents. It downloads the Windows file to `incoming/windows/perf.json` and passes it and the job conclusion to the [platform coverage check](contract.md#platforms). A failed or timed-out job, missing file or uncovered benchmark makes the weekly red immediately. A Windows benchmark that was only [too slow](contract.md#windows-benchmarks-are-baselines) warns instead. The report opens or updates the `weekly-failure` issue and holds the minor release without freezing merges.

The Windows runner has 100 minutes inside the 110-minute performance step. The [52-minute proof](https://github.com/Jianyu010/TeamUp/issues/598#issuecomment-7972199428) ran out of time before six benchmarks started. Two unfiltered diagnostics took [90 minutes](https://github.com/Jianyu010/TeamUp/issues/598#issuecomment-7967361209) and [61 minutes](https://github.com/Jianyu010/TeamUp/issues/598#issuecomment-7970860592) on different revisions. The larger budget gives later benchmarks more time to run with the doubled Windows deadlines. The remaining ten minutes allow time to stop child processes and save results. Its databases are on `D:` when the runner has it, as in the nightly. The job uploads the judged file before checking exclusions.

Windows reads reviewed exceptions from `windows_exclusions.weekly` through `scripts.ci.scenario_exclusions`. Only the Windows performance step sets `TEAMUP_SCENARIO_EXCLUDE`. The report rejects any listed ID absent from Linux. When the list is nonempty, a separate five-minute step gives the runner four minutes to check just those IDs, writes `results/weekly_windows_excluded/perf.json` outside the judged artifact and warns if any pass.

NP-18 checks expiry and revocation of a [private macOS offline grant](../modules/client-console.md#offline-workspace-on-macos). Windows uses an authenticated loopback Console without that grant. The cross-component tests in `tests/system/test_console_transcript.py` verify that disabling an account removes its rooms and blocks transcript access on the plain Console.

NP-22 through NP-26 use the [private desktop listener](../modules/client-console.md) for warm room previews. Linux retains these benchmarks, including switching under load and checking the local cache. On Windows NP-11 verifies the latest page, the older cursor and page, and catch-up after a new post. It checks room names, membership scope, roster acknowledgements and board versions across 1,000 and 3,000 rooms. These checks do not measure switching under load. Windows cross-component tests also cover transport recovery and a member leaving during an in-flight roster read.

The plain Console test `tests/system/test_console_recovery.py::test_console_tracks_presence_across_rooms` keeps one session open across two rooms. It checks that alternating heartbeats update shared and room-specific members without background presence reads. Each roster request reads presence once. After the Server's 45-second heartbeat lifetime, the same rosters must show the peers offline without stale reachability.

Nightly and weekly also run NP-19, which checks concurrent sends and directed notice delivery across sessions attached to one Client. See the profiles, reproduction commands, and observed load results. [Shared Client session load](shared-client-load.md)

Nightly and weekly run NP-28 through the real Client and Server and a local Codex queue fixture. Each tier varies the mention arrival rate, session and room counts, and Board revisions. Weekly sends ten times as many mentions in each profile. The report includes unique mentions processed, queue adds and edits, peak outstanding submissions, batch sizes, payload sizes, and wake latency. [Codex batching load profiles](contract.md#codex-batching-load)

### Focused rooms

The [focused room contract](../modules/focused-rooms.md) adds checks to each scheduled suite.

- **Nightly NS-19** drives the real Server lifespan on a controlled clock. It covers the lease notice at 15 minutes through the periodic sweep, acknowledgment that is scoped to the recipient and safe to repeat, renewal within the window, the new window an extension opens, expiry at equality with late operations rejected, the continuation of unfinished work in the parent with restricted content left in the child, and the offer moving to a new leader. Restarts exercise the startup sweep and confirm that a later sweep adds no duplicate continuation.
- **Nightly and weekly NP-16** runs concurrent parents and children, parent archive races against child creation, repeated renewal with racing duplicate requests, and roll-up without orphaned or duplicated work. Nightly uses 4 parents with 16 children and three renewal rounds. Weekly uses 10 parents with 100 children and four rounds. A separate child crosses the parent's inactivity boundary through 28 nightly or 72 weekly renewals. Leases follow a controlled clock, and startup sweeps keep wall-clock time bounded. The report measures request latency under contention, the time from restart until each expiry is visible, and the time until the sweep settles.
- **Nightly and weekly NP-20** checks that short-lived sessions can join a focused room, work directly on its tasks, and leave and retire while the next set joins. It verifies the room roster and task history after departures. [Focused-room session churn](focused-session-churn.md)
- **Weekly WE-07** is a compact real-agent scenario. An agent opens a focused room and invites a teammate by DM, the teammate joins through its notifications without a wake, leadership is handed over, and the new leader finishes the verified work and closes the room so the remaining work continues in the parent. The verdict reads DM history, membership, board acknowledgment, task events, leadership notices and the archived room through MCP.

Scenario databases, browser profiles, and recovered snapshots live under a disposable runner directory. The workflow removes the directory after the tests. NP-10 captures a live database during writes, restores it in isolation, reconciles post-snapshot decisions and checks the recovered Server on both platforms. Linux uses a local transport adapter to exercise the off-host receiver. On Windows the [backup contract](../modules/server-backup.md#windows-host-492) supports local snapshot and restore only. NP-10 runs `snapshot_sqlite.py`, hashes the published snapshot and runs the same restore and recovery checks. Windows metrics carry `capture=local_snapshot` because the timing omits the receiver. Deployment SSH and off-host storage remain part of the operator recovery procedure.

NP-10 gives snapshot and restore 20 and 25 seconds respectively, inside a 35-second subprocess limit. Windows doubles all three limits. Only a subprocess timeout or exit code 1 with the tool’s exact SQLite timeout message alone counts as a deadline miss. Extra warnings and concurrent write errors remain visible and block the run.

## Scheduling

GitHub cron runs often start 3–5 hours late. `gate-tick.yml` runs every 15 minutes to advance the merge queue and dispatch nightly, weekly, and dashboard jobs when they are due under the `cadence` settings in `policy.json`.

| Job | Schedule (Asia/Shanghai) |
| --- | --- |
| nightly | Every day at 02:00 |
| weekly | Every Sunday at 04:00 |
| Dashboard statistics | Every day at 09:30 |

You can also dispatch any of the three jobs from the Actions page.

## Versions and releases

Final release tags use the format `vX.Y.Z`. The baseline tag is `v0.1.0`.

- **Development builds.** Builds on `main` use `X.Y.(Z+1).devN`, where N counts first-parent commits on `main` since the latest tag. `scripts/ci/version.py` computes the version and writes it to the results file's `version` field.
- **Patch releases.** Tag the next patch release, `X.Y.(Z+1)`, when nightly passes and there are new commits since the last tag (N > 0).
- **Minor releases.** Tag the next minor release, `X.(Y+1).0`, when weekly passes and a PR has been merged since `vX.Y.0`.
- **Release notes.** `scripts/ci/release.py` generates the notes deterministically without calling a model. They include the merged PRs by category, the closed issues, the contributors, and a table of evidence for the suite with scenario counts, pass counts, and run links.
- The release script requires a target commit newer than the latest tag.
- **Release list.** The upgrade tests start from the releases in `RELEASES` of `tests/_old_release.py`. While a published release is newer than the last one there, the release script keeps one issue open that names it. The issue blocks no merge, and the script closes it when the list has caught up. A problem with this check prints a warning and never fails the release.

### Public release feed

The GitHub Release notes and the [public artifact feed](contract.md#public-release-feed-schema-1) have separate publication paths. After a validated build is uploaded to its public release, dispatch **Release feed** from `main` with its tag, product, architecture, and the SHA-256 recorded by the trusted build. Publish a development build as a GitHub prerelease, and select only the builds intended for Preview. Stable packages use the final tags created by the green release gates. The feed workflow can run independently for each product and architecture.

Trusted automation can call the same entry point after setting `GITHUB_REPOSITORY` and a `GITHUB_TOKEN` with repository Contents and Pages write permissions.

```bash
python3 -m scripts.ci.release_feed --tag v0.4.0 --product client \
  --architecture arm64 --sha256 "$BUILD_SHA256"
```

The publisher checks anonymous artifact downloads and waits for the GitHub Pages feed to match `ci-data`. Release builds must pin the artifact to a commit reachable from `main`. A Mac source export must provide that commit as `GITHUB_SHA` when building. The runner needs access to GitHub Releases, the asset CDN, GitHub Pages, and the API. A failed artifact verification preserves the existing feed. If the branch was updated and Pages still needs a build, rerun the same publish request. For the ad hoc macOS pilot, publication makes a package available for manual installation. Server updates require a separately verified bundle for the host architecture.

## Dashboards

Results and statistics are published to the `ci-data` branch. GitHub Pages serves the site from the root of that branch. See the [dashboard README](../../dashboards/README.md) for a guide to the pages.

| Page | Data |
| --- | --- |
| Overview | Latest nightly and weekly status, version, and repository summary |
| CI | Daily pass rates for CI and AI Review on PRs and `main`, nightly and weekly pass rates, merge throughput, freeze status, and scenario stability |
| Repository | Stars, forks, issues and PRs, downloads, and time since the last release |
| Performance | Nightly performance, including DM latency, five-agent rooms at three load levels, and performance degradation as history grows |
| Agents | Weekly scenarios and metrics from real agents |

### Job time limits

A job that runs out of time reports as cancelled and blocks the gate, so it looks like a flaky check. The daily `Dashboard` run therefore has a job, `Job Time Limits`, that compares the test jobs of the day before (UTC) with their own `timeout-minutes`. It covers `pr.yml`, `nightly.yml` and `weekly.yml`. A job that reached 70 percent gets a warning on the run and comes first in the table of the job summary. Split such a job rather than raise its limit. This is a report only: it never fails a run, the gate does not read it, and it is not published to `ci-data` or the pages.

- **It reads a sample.** Each workflow has at most 50 runs read, because the merge gate uses the same hourly API quota. Re-runs come first, then the runs whose wall time is nearest to the workflow's longest job limit: shorter runs ended early, and much longer ones mostly waited for runners. Every row says how many of the day's runs were read. The status is `under 70%` only when all of them were read and every one of the job's times is known; otherwise it is `highest seen`, and a slower run may exist.
- **It skips the day** with a notice when fewer than 500 API calls are left in the hour.
- **The limits come from the workflow files on `main`.** A job without `timeout-minutes` has GitHub's 360 minutes. A job name or limit it does not understand is `unknown limit`; that includes matrix jobs and jobs that only a pull request adds. A workflow file laid out in a way it does not understand is refused as a whole, and so is a run list it could not read: the row then says so and the status is `unknown`.
- **`cancelled at its limit`** means that the job was cancelled after its whole limit. The linked job page says whether the limit was the reason or, rarely, a newer run.
- **Step limits are not compared.** A step can run out of its own time while its job is below 70 percent.

Run it for any day with a token that can read Actions. The table goes to the file in `GITHUB_STEP_SUMMARY`.

```bash
GITHUB_REPOSITORY=Jianyu010/TeamUp GITHUB_TOKEN=$(gh auth token) \
  GITHUB_STEP_SUMMARY=job-limits.md python3 -m scripts.ci.job_limits --date 2026-12-24
```

## Labels

`issues.yml` processes new issues in this order.

1. Apply `agent/human-only` and `status/review-needed` to issues opened by people and mention the owner in a comment. Leave assignments unchanged.
2. Use the model on hp-laptop to apply `type`, `source`, `priority`, `area`, and `size` labels according to the [labeling standard](labeling.md).
3. Check the required label categories and apply `status/triage` if any are missing.

`claims.yml` handles new `/claim` and `/unclaim` comments on issues. See the [claim rules](labeling.md).

The `pr-labels` job in `gate-queue.yml` maintains `gate/*-failed` and `pr/no-issue` on PRs and mirrors `type/*` from linked issues. These are informational labels. The gate checks for linked issues independently via `1 · Linked Issue`, using the same rule as `pr/no-issue`. Release notes group PRs by `type/*`.

## Fork triage

Read the diff before applying `ci/accepted` as admin or maintainer. The
[admission contract](contract.md#external-ci-admission) allows a week of
bounded retries on the same file set. The first run and up to seven follow-up
runs share that budget. Keep GitHub approval enabled for all external
contributors. Runs created before the new CI run names need manual approval.
Use `pr/hold` to pause further approvals and remove `ci/accepted` to revoke.
Cancel any active jobs separately.

**Applying `ci/accepted` can lead to an automatic merge.** The author must
link an issue and stay within the accepted file set. Only additions and
edits to eligible Markdown guides qualify (six files and 200 changed lines
at most). A trusted review with zero findings and all required checks must
cover this exact head and current main. Any other change needs a maintainer
to review the final revision and apply `ready`.

## Maintainer operations

- **Approve a protected change.** Review the diff and apply `ready`.
- **Hold a PR.** Apply `pr/hold`.
- **Reevaluate the gate.** Run `Gate queue` from Actions. You can optionally provide a PR number.
- **Rotate the merge token.** Replace the `TEAMUP_MERGE_TOKEN` secret with a fine-grained token scoped to this repository. Grant these permissions.
  - Read and write for Contents, Pull requests, Issues, and Workflows.
  - Read-only for Metadata.
  - Optional read-only access to Administration for traffic statistics.
- **Add a runner.** Follow the comments in the registration script and pass the registration token through stdin to keep it out of command-line arguments.

### AI review for accepted forks

After all required jobs succeed on the same native run, the hosted queue
checks the admission again. It sends complete public text patches to the
private worker's chat-only interface. The worker receives no checkout or
tools. Set `FORK_REVIEW_MODEL` to select a supported relay model. Otherwise
the job uses `AUTOLABEL_MODEL` or its checked-in default.

The queue verifies a separate `Fork review #N` status from the trusted
review job. PR comments explain the result. Editing a comment or resolving
a thread cannot grant approval. Any finding, including P2, keeps automatic
merging blocked. Push a fix to request another review. Incomplete or
unavailable feedback requires manual inspection. The `3 · Review Findings`
status only covers the collaborator OpenCode ledger. On an outside PR it is
always green, and [that is not evidence of a review](#ai-review-findings).
