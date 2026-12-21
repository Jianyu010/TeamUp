# Collaboration parity verdict (draft)

**Status: draft (follow-up to the first verdict, merged as `62ee94d7`).** A parity claim requires a passing release CI job invoking the runner with `--release`. That CI condition is now met: the push run for `74b4fe16` ran `run_matrix.py --release` in its Contract job on Linux, 128 passed, successful at about 13:37Z on 2026-12-20 (run 50631467092, job 156231176859). That run is Linux, single-host and simulated, so this document makes no parity claim for live use, multiple machines or Windows. Evidence through msg-65108. This document records, for every capability, backend and OS, whether parity is reached and on what evidence. It does not claim parity where the evidence is simulated. The [parity target](collaboration-parity-v1.md) and the [parity evidence](parity-evidence.md) documents remain the contracts; this page is the verdict over today's evidence.

Sources: the TeamUp Backend Design room from msg-62736 to msg-65108, and `docs/architecture/parity-evidence.md`. Main SHAs are per row.

## How to read a row

- Rows are capability x backend (Native, Slack, Feishu) x OS (macOS, Windows). A row with OS `CI/Linux` came from a CI job.
- `Member` means a session. An account's sessions on different machines are different members, and a machine is just an entrypoint (msg-64107).
- `Verdict` is one of `pass`, `fail`, `gap`, `blocked`, `n/a`, `pending-merge`, `partial`. `partial` means the required positive node passes and a required node is skipped or missing, so the cell is not a pass. `pending-merge` is a pass observed at an unmerged head whose CI is not green; it is not a pass on main.
- `Revision` is the commit the evidence was produced at. A PR head is not main; those rows say so and are pending that PR's merge.
- `Kind` is `simulated` (MockTransport, offline fixture, fake adapter or in-memory fake), `live` (real provider, installed build, real harness or second host) or `none` (no evidence exists).
- A diagnostic run never counts as parity. The 10/10 run with a widened environment in msg-62860 is recorded as a `gap`.
- Where rows for one cell disagree, the note says why. The row at the most recent revision is the current one; an unmerged PR head does not replace a main row until it merges.
- Leads fill the open cells from the 20:30 matrix.

## Matrix

Historical rows and current evidence: a row whose Revision names `3c70e199` is a historical measurement at that head and is not re-run per capability. The macOS isolated run at `74b4fe16` (`run_matrix.py --release`, 128 passed, simulated and single-host) supersedes only the aggregate macOS release-gate result measured at `3c70e199`. It does not supersede the per-capability `3c70e199` rows below, and it does not supersede the `CI/Linux` row measured at `3c70e199`, which is a CI result.

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| identity | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | identity_and_replay positive and negative nodes in an aggregate `--release` run of 125; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| identity | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; no live provider account; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| identity | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; no live provider account; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| rooms and admission | Native | macOS | pass | msg-62810, msg-62814 | main `afc9791f` | simulated | The macOS console already routes all seven member-scoped routes; read-only confirmation, nothing run |
| rooms and admission | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | wake_and_invitations nodes: acceptance, revocation, consent recheck; not wake delivery; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| rooms and admission | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; invitation admission only; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| rooms and admission | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; invitation admission only; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| rooms and admission | Native | Windows | gap | issue #450, PR #452 | PR #452 merged as `e4485671`; measured at `afc9791f`; not re-run at main | simulated | Seven member-scoped Console routes return 404; #452 is docs-only; not re-run at the merge commit |
| boards | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | board_cas positive and negative nodes in the aggregate run; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| boards | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| boards | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| boards | Native | Windows | pass | msg-62860, msg-62864 | main `afc9791f` | simulated | Positive board CAS passes; single host, synthetic sessions |
| boards | Native | Windows | gap | msg-62860, msg-62864 | main `afc9791f` | simulated | Negative CAS needs AF_UNIX, which Windows lacks; covered on macOS only |
| boards | Native | Windows | pending-merge | msg-62913 | PR #454 merged as `6965240c`; measured at `3c7fb5f9`; not re-run at main | simulated | Pre-merge: positive CAS 3/3; the three handoff CAS cases skip for AF_UNIX; not re-run at the merge commit |
| boards | Slack | Windows | blocked | msg-62860 | main `afc9791f` | simulated | Positive CAS is among 13 stock fixture failures (WinError 10106); rerun after #454; superseded by the main `1e0c4f04` rows (msg-63450) |
| boards | Feishu | Windows | blocked | msg-62860 | main `afc9791f` | simulated | Same fixture block; no product failure claimed; superseded by the main `1e0c4f04` rows (msg-63450) |
| tasks | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | task_serialization nodes in the aggregate run; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| tasks | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| tasks | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| DMs and privacy | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | secure_private and private_denied nodes in the aggregate run; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| DMs and privacy | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; zero group I/O asserted; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| DMs and privacy | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; zero group I/O asserted; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| DMs and privacy | Native | Windows | pass | msg-62860, msg-62864 | main `afc9791f` | simulated | Both private pairs pass; single host, synthetic sessions, no live transport |
| DMs and privacy | Native | Windows | pending-merge | msg-62913 | PR #454 merged as `6965240c`; measured at `3c7fb5f9`; not re-run at main | simulated | Pre-merge: private tests 12/12 under cp936 with utf8_mode=0; not re-run at the merge commit |
| DMs and privacy | Slack | Windows | blocked | msg-62860, msg-62864 | main `afc9791f` | simulated | Stock release set 5 passed, 13 failed; authority startup WinError 10106; rerun after #454; superseded by the main `1e0c4f04` rows (msg-63450) |
| DMs and privacy | Feishu | Windows | blocked | msg-62860, msg-62864 | main `afc9791f` | simulated | Same 13 stock failures; the fixture child lacks SYSTEMROOT; superseded by the main `1e0c4f04` rows (msg-63450) |
| DMs and privacy | Slack | Windows | gap | msg-62860 | main `afc9791f` | simulated | Diagnostic only: 10/10 with a widened environment; not evidence |
| DMs and privacy | Feishu | Windows | gap | msg-62860 | main `afc9791f` | simulated | Same diagnostic run; not evidence |
| wake | Native | macOS | gap | msg-62740, msg-62743 | main `afc9791f` | none | Both macOS workers report no wake-delivery parity evidence |
| wake | Native | macOS | gap | msg-62808, msg-62879 | main `afc9791f` | simulated | A wake can reach an unbound session; bridge session validation is unproven and external (#48) |
| wake | Native | Windows | gap | msg-62741, msg-62768, msg-62796 | main `8e075a07` | simulated | Core-level targeting only; no production wake verification or live foreground selection |
| wake | Slack | Windows | gap | msg-62799, msg-62871 | main `afc9791f` | none | No provider-origin automatic wake, bystander or polling measured |
| wake | Feishu | Windows | gap | msg-62799, msg-62871 | main `afc9791f` | none | No automatic or polled wake evidence from any Windows run |
| retries | Native | macOS | gap | parity-evidence.md | main `7e118cf3` | simulated | An uncertain reservation stays blocked for the same client request id; no authoritative lookup path |
| retries | Native | Windows | gap | parity-evidence.md, msg-62872 | main `7e118cf3` | simulated | Same residual; a definite rejection and an uncertain outcome are not separable at the adapter boundary |
| retries | Slack | Windows | pass | msg-62806, msg-62799 | main `afc9791f` | simulated | Transport cases include throttle retry and lost ack; no automatic resend |
| retries | Feishu | Windows | pass | msg-62806, msg-62799 | main `afc9791f` | simulated | Same transport retry cases; synthetic transports only |
| retries | Slack | Windows | blocked | msg-62806 | main `afc9791f` | simulated | The original designated-window fixture fails with WinError 3 on `/tmp`; a temporary copy passed 2; fixture failure; #454 merged at 6965240c; rerun at main pending |
| retries | Feishu | Windows | blocked | msg-62806 | main `afc9791f` | simulated | Same original-fixture failure; fixed in PR #454; fixture failure; #454 merged at 6965240c; rerun at main pending |
| retries | Slack | Windows | pending-merge | msg-62913 | PR #454 merged as `6965240c`; measured at `3c7fb5f9`; not re-run at main | simulated | Window Slack 100 passed; no duplicate post after a lost receipt; not re-run at the merge commit |
| retries | Feishu | Windows | pending-merge | msg-62913 | PR #454 merged as `6965240c`; measured at `3c7fb5f9`; not re-run at main | simulated | Window Feishu 50 passed; no duplicate post after a lost receipt; not re-run at the merge commit |
| retries | Slack | CI/Linux | fail | msg-62912, msg-62915 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Contract job: `test_designated_window[slack-100]` expected cursor 0 and got 1; confirmed #441 fixture regression (msg-62986); fixture fix merged in #441 (bbd39185); re-run at main pending |
| faults | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | All 48 transport nodes in the aggregate `--release` run of 125; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| faults | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; no live provider or real rate limit; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| faults | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; no live provider or real rate limit; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| faults | Native | Windows | gap | msg-62872 | main `afc9791f` | simulated | Native faults cover Client retry and reservation only; Server-side dedup is not exercised |
| ordering | Native | macOS | n/a | PR #470, msg-63752 | main `8cdf260b` | simulated | Native ordering cells `native-late_row`, `native-duplicate_reference` and `native-reordered_history` exist (#470, issue #459); the adapter declares `order none`, so this is `n/a` by declaration; ordering coverage, not a parity claim; no macOS run recorded |
| ordering | Native | Windows | n/a | PR #470 ([description](https://github.com/Jianyu010/TeamUp/pull/470)), msg-63527 (confirmed in msg-63533), the PR #470 pre-merge local Windows run (113/12/3; branch `feat/459-native-ordering`, revision not stated) | PR #470 merged as `8cdf260b`; measured on the PR branch (`feat/459-native-ordering`), no commit recorded | simulated | Native ordering cells `native-late_row`, `native-duplicate_reference` and `native-reordered_history` exist (#470, issue #459); the adapter declares `order none`, so this is `n/a` by declaration; ordering coverage, not a parity claim; the cells ran in that pre-merge local Windows run; not re-run at main `8cdf260b`; the report is LH-lead121901's (msg-63527), not LuckySamoyed's; `9c02e3a2` was the dependency baseline, not the tested commit |
| ordering | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Standalone gate 77 passed, including early_end_without_head; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| ordering | Slack | Windows | pass | msg-62799 | main `afc9791f` | simulated | 25 external ordering cases; synthetic transports, subprocess and external network blocked |
| ordering | Slack | macOS | gap | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | The `latest`/`inclusive` walk is unverified against the vendor reference; fixtures pin behaviour only |
| ordering | Slack | Windows | gap | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | Same vendor-semantics gap; no recorded real response |
| ordering | Feishu | macOS | n/a | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | The adapter declares `order none`; status reports ordering unsupported |
| ordering | Feishu | Windows | n/a | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | Same declaration; the gate's Feishu cells pin the best-effort head, not an ordering claim |
| recovery | Native | macOS | pass | msg-62761 | main `ab08a125` | simulated | `test_release_crash_recovery` 6 passed with `env -i` and a throwaway HOME |
| recovery | Native | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | migration and crash_recovery cells inside the aggregate run; per-cell not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| recovery | Slack | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| recovery | Feishu | macOS | pending-merge | msg-62828 | PR #441 merged at `bbd39185` (main `37935ed7`); measured at `3c70e199` | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; PR #441 merged at bbd39185; re-run at main pending |
| recovery | Native | macOS | gap | msg-62837, msg-62901 | main `afc9791f` | simulated | The durable room-command queue has no owner abandon or resolve command; blocked rows stay blocked |
| recovery | Native | Windows | gap | parity-evidence.md | main `7e118cf3` | simulated | The native fault composition is a Mailbox test fixture; production native does not use the Mailbox; the release crash_recovery cell now passes at main `74b4fe16` (#94, msg-65076), which does not close this Mailbox-fixture gap; see the #94 Windows row below |
| connection setup | Native | Windows | fail | msg-62765 | main `8e075a07` | simulated | `settings.cjs` second waiter returns a stopped endpoint; stale returns 0/1/3 for N=1,2,4 |
| connection setup | Native | Windows | pending-merge | msg-62779, msg-62809 | PR #446 merged as `3e2f5d15`; measured at `a3541d8b`; not re-run at main | simulated | Rerun: 0/0/0 stale returns, all switched callers rejected, one launch per case; not re-run at the merge commit |
| connection setup | Native | Windows | pending-merge | msg-62771, msg-62783 | PR #446 merged as `3e2f5d15`; measured at `a3541d8b`; not re-run at main | simulated | 110 Node and 18 Python isolated; no packaged Electron, real safeStorage, live credentials or cross-host; not re-run at the merge commit |
| connection setup | Native | Windows | gap | msg-62901, msg-62749 | main `8e075a07` | simulated | Simulated only until an installed #41 build runs it; saved-profile recovery and real helper operation untested |
| connection setup | Native | macOS | blocked | msg-62753, msg-62773 | main `afc9791f` | none | No approved isolated macOS environment or matrix; App 0.4.1 excluded; the Haowen lane has not started |
| wake | Native | macOS, Windows | gap | #48, msg-62947 | main `7e118cf3` | none | The DSH bridge detects an unserved session by matching controller error text; no typed signal exists yet; external dependency |
| harness (cross-component) | Native | macOS | blocked | msg-62956 | main `7e118cf3` | none | `tests/system/test_cross_component.py::test_register_room_message_notice_ack` fails when a system HTTP proxy is set: `tests/scenarios/_stack.py` builds its loopback httpx client without `trust_env=False`; fixture bug, the product's loopback clients already set it; test-only fix pending |
| faults | Native | Windows | pass | msg-62932, msg-62937, msg-62942, msg-62973, msg-62977, msg-63044 | main `8302bc97` (PR #448, merged) | simulated | The malformed-401 mapping found at b820b604 is fixed and merged; residual: publish_board and the membership kinds have independent probe evidence only, no checked-in durable case (msg-62974) |
| retries | Native | Windows | pass | msg-62977, msg-62982, msg-63044 | main `8302bc97` (PR #448, merged) | simulated | Junfei Lead's durable oracle: 32/32 plus 12/12 membership = 44/44 across 11 command kinds, one operation ID and one effect; the 44 probes are independent evidence, and publish_board and the membership kinds have no checked-in durable case |
| release gate | all | macOS | pass | msg-62944 | main `afc9791f` | simulated | Local isolated run: `run_matrix.py --release` 123 passed (48 transport + 27 ordering + 48 release); not a CI job |
| release gate | all | CI/Linux | pass | CI run 50631467092, job 156231176859, msg-65048 | main `74b4fe16` | simulated | The push run's Contract job ran `run_matrix.py --release`: 128 passed, job successful, about 13:37Z on 2026-12-20; Linux, single-host, simulated |
| release gate | all | macOS | pass | task #87 report, msg-65032 | main `74b4fe16` | simulated | Local isolated run: `run_matrix.py --release` exit 0 in 123 s, 128 passed (48 transport + 32 ordering + 48 release) |
| faults | Native | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Native 9/9; `test_v1[native-disconnect]` distinguishes not_sent from outcome_unknown and `test_v1[native-restart_retry]` covers command_not_sent, generation block, no automatic resend on unknown and same-operation recovery; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| faults | Slack | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Slack 9/9; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| faults | Feishu | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Feishu 9/9; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| ordering | Slack | Windows | pass | msg-63001, msg-63017 | main `7e118cf3` | simulated | Ordering Slack 15/15 |
| ordering | Feishu | Windows | n/a | msg-63001, msg-63017 | main `7e118cf3` | simulated | 10/10 under `order none`; n/a by declaration |
| faults | all | macOS | pending-merge | msg-63005 | PR #448 `ae58a346` (now merged as `8302bc97`; not re-run there) | simulated | test_faults 27/27 (9 per backend); Native NS-20J 1/1 and upstream send errors 72/72; the macOS requirement for #448 is met |
| retries | Native | Windows | pass | msg-63044 | main `8302bc97` | simulated | Server-side: `tests/server/src/teamup_server/test_room_commands_http.py::test_durable_send_checks_actor_and_replays_without_a_second_message` passed on a real loopback Server (wrong actor denied, same receipt, one reader-visible message); this partly addresses gap 3 |
| retries | Native | Windows | gap | msg-63065, msg-63066 | main `8302bc97` | simulated | Client-Server lost reply (send_message, unkeyed create_room): 2/2, a real Server behind a dropping relay, restart and reopen, one operation ID, one effect; independent probe, not checked in |

## macOS acceptance matrix from #46 (P1+P2)

Executed by Haowen Worker1 on main `afc9791f`, macOS 26.6.2 arm64, Python 3.13.18. P1 ran with `env -i`, a temporary HOME and TMPDIR and `NO_PROXY=127.0.0.1,localhost`; every row is simulated or offline (real Server and Client, MCP and UDS, with fake harness sockets and MockTransport). No row is a live parity claim. The `7e118cf3` and `8302bc97` reruns were in progress when this draft was written; these rows are superseded by the `8302bc97` rerun when it lands, and only the main-revision rerun counts as `pass` (msg-63056, msg-63057, msg-63060).

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| acceptance (nightly, 9 files) | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | 20 passed, 0 failed, 0 skipped in 118.69s |
| identity | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns04_members 2 passed: register and find over HTTP and MCP |
| rooms and admission | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns05_rooms 1 passed: room creation and join; non-member refusal |
| boards | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns06_board 2 passed: board gate over HTTP and MCP |
| mentions and notices | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns07_mentions 1 passed: live notice, offline backfill once, idempotent resend, no replay after restart |
| DMs and privacy | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns08_private 1 passed: two-member conversation |
| wake (DM) | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns08_dm_wake 2 passed: same and cross account, three bindings, unauthorized sender blocked, recipient-only prompt, no DM body logged |
| tasks | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns18_task_details 3 passed: addressed visibility, task tools and persistence, tracer invalidation |
| rooms and admission (room sync) | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns20_room_sync 6 passed: baseline, racing write, catch-up without SSE, scope, hidden page, archive, left room |
| DMs and privacy | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | test_ns37_private_lifecycle 2 passed: private lifecycle end to end; public churn and quiet inactivity |
| retries | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | NS-20J on main 1 passed in 145.91s: same operation_id, no automatic resend |
| acceptance (system workflow, 5 files) | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | 8 passed in about 35s: task, focused room, room archive, cross-component, shared binding retirement |
| wake | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | integration wake, 5 files, 8 passed in 24.56s: only the mentioned attached session woken, unauthorized and unbound not woken, same-key reply once |
| rooms and admission | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | creation, public admission, non-member refusal (NS-04, NS-05, system focused_room and cross_component) |
| rooms and admission | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | private admission, invite, revoke, remove (NS-37, NS-08 private, system shared_binding_retirement) |
| boards and tasks | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | board and task updates (NS-06, NS-18, system task_workflow and focused_room) |
| retries | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | same-ID retry after restart (NS-20J on main, NS-07 idempotent resend) |
| wake | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | targeted room wake, one target once and zero bystanders (integration test_wake); the bystander in test_wake is not wake-eligible (empty grant); the two-eligible case is gap 23 |
| wake | Native | macOS | gap | msg-63056 | main `afc9791f` | simulated | targeted room wake with two siblings both wake-eligible: no dedicated case; named gap 23 |
| wake (DM) | Native | macOS | pass | msg-63056 | main `afc9791f` | simulated | DM wake and no DM leakage (NS-08B, NS-08C; two accounts, three bindings) |
| retries | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | test_designated_window.py 2 passed (slack-100, feishu-50) |
| faults | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | test_transport.py 21 passed (7 cases x 3), offline fake |
| faults | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | test_faults.py 27 passed (9 cases x 3), offline fake |
| ordering | Slack | macOS | pass | msg-63057 | main `afc9791f` | simulated | test_ordering.py: the Slack cells pass, offline fake |
| ordering | Feishu | macOS | n/a | msg-63057 | main `afc9791f` | simulated | test_ordering.py: the Feishu cells execute and pass, but the adapter declares `order none`, so n/a by declaration (named gap 10) |
| ordering | Slack | macOS | pass | msg-63057 | main `afc9791f` | simulated | test_reordered_history.py: the Slack cells pass, offline fake |
| ordering | Feishu | macOS | n/a | msg-63057 | main `afc9791f` | simulated | test_reordered_history.py: the Feishu cells execute and pass, but the adapter declares `order none`, so n/a by declaration (named gap 10) |
| release gate | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | run_matrix.py standalone gate 75 passed (48 transport + 27 ordering) |
| release gate (collaboration) | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | release parity, 8 files, 48 passed in 146.63s; 16 nodes per provider (48 release nodes = 24 cells x 2 across three providers) |
| faults (provider) | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | providers/test_external.py 36 passed |
| connection setup (CLI profile) | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | providers/test_feishu_profile.py 10 passed; not a parity claim |
| faults | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | group-only send and history, simulated: transport 21 and faults 27; history is polled or manual, no SSE |
| faults | Slack, Feishu | macOS | blocked | msg-63057 | main `afc9791f` | simulated | group-only send and history, live: no approved private test chat or credentials; named gap 24 |
| rooms and admission | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | group-only room creation, admission, invite-revoke-remove, board, task, wake and private, simulated; private returns private_transport_unavailable before any group I/O |
| acceptance (designated profile) | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | designated single-host profile, 8 cases x pos/neg = 16 nodes each; projection, outbox and wake scheduled by the Client |
| ordering | Slack | macOS | pass | msg-63057 | main `afc9791f` | simulated | latest/inclusive walk is fixture-pinned only; vendor semantics unverified (named gap 9) |
| ordering | Feishu | macOS | n/a | msg-63057 | main `afc9791f` | simulated | declares order none; ordering unsupported is recorded as n/a, not pass |
| DMs and privacy | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | designated secure_private positive: no leak to the group wire |
| DMs and privacy | Slack, Feishu | macOS | pass | msg-63057 | main `afc9791f` | simulated | group-only refusal |
| DMs and privacy | Slack, Feishu | macOS | blocked | msg-63057 | main `afc9791f` | simulated | live secure path blocked; named gap 24 |
| faults | Slack, Feishu | macOS | blocked | msg-63057 | main `afc9791f` | simulated | real provider rate limits, real accounts, real history, cross-machine and Windows: NOT_RUN or BLOCKED; named gap 24 |

### Windows measured at main `1e0c4f04` (#51 C, history)

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| boards | Native | Windows | partial | msg-63462 | main `1e0c4f04` | simulated | Stock board_cas positive passes; the negative leadership handoff is skipped for AF_UNIX (gap B); the required negative node is SKIPPED for AF_UNIX on Windows, so the gate counts the cell as invalid and unverified (#51 C); history at `1e0c4f04`, superseded by the `74b4fe16` row below (#94, msg-65076) |
| DMs and privacy | Native | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | Stock private_denied and secure_private pass; five passes per backend across the three modules in 66.9s; no live evidence; secure_private and private_denied at 2 pass per backend in the #51 C gate run; the plain-pytest 15 passed / 3 skipped run (msg-63450) is supporting evidence |
| boards | Slack | Windows | partial | msg-63462 | main `1e0c4f04` | simulated | Stock board_cas positive passes; the negative leadership handoff is skipped for AF_UNIX (gap B); the required negative node is SKIPPED for AF_UNIX on Windows, so the gate counts the cell as invalid and unverified (#51 C); history at `1e0c4f04`, superseded by the `74b4fe16` row below (#94, msg-65076) |
| DMs and privacy | Slack | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | Stock private_denied and secure_private pass; five passes per backend across the three modules in 66.9s; no live evidence; secure_private and private_denied at 2 pass per backend in the #51 C gate run; the plain-pytest 15 passed / 3 skipped run (msg-63450) is supporting evidence |
| boards | Feishu | Windows | partial | msg-63462 | main `1e0c4f04` | simulated | Stock board_cas positive passes; the negative leadership handoff is skipped for AF_UNIX (gap B); the required negative node is SKIPPED for AF_UNIX on Windows, so the gate counts the cell as invalid and unverified (#51 C); history at `1e0c4f04`, superseded by the `74b4fe16` row below (#94, msg-65076) |
| DMs and privacy | Feishu | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | Stock private_denied and secure_private pass; five passes per backend across the three modules in 66.9s; no live evidence; secure_private and private_denied at 2 pass per backend in the #51 C gate run; the plain-pytest 15 passed / 3 skipped run (msg-63450) is supporting evidence |
| identity | Native | Windows | gap | msg-63462 | main `1e0c4f04` | simulated | identity_and_replay: 2 fail at `tests/scenarios/_stack.py:635`, the harness readiness bug #469 (fixed by #474), not a product gap; history at `1e0c4f04`, superseded by the `74b4fe16` row below, where the cell passes (#94, msg-65076) |
| tasks | Native | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | task_serialization: 2 pass; never entered `harness.listening()` |
| identity | Slack | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | identity_and_replay: 2 pass in the #51 C gate run |
| tasks | Slack | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | task_serialization: 2 pass; never entered `harness.listening()` |
| identity | Feishu | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | identity_and_replay: 2 pass in the #51 C gate run |
| tasks | Feishu | Windows | pass | msg-63462 | main `1e0c4f04` | simulated | task_serialization: 2 pass; never entered `harness.listening()` |

### Windows measured at main `74b4fe16` (#94)

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| boards | Native | Windows | pass | msg-65076 | main `74b4fe16` | simulated | #94: board_cas 6/6 in the Windows `--release` run, 0 skipped, the entire suite including three negatives; supersedes the `partial` row at `1e0c4f04`, where the negative node was skipped for AF_UNIX |
| boards | Slack | Windows | pass | msg-65076 | main `74b4fe16` | simulated | Same run: board_cas 6/6, 0 skipped, the entire suite including three negatives; supersedes the `partial` row at `1e0c4f04` |
| boards | Feishu | Windows | pass | msg-65076 | main `74b4fe16` | simulated | Same run: board_cas 6/6, 0 skipped, the entire suite including three negatives; supersedes the `partial` row at `1e0c4f04` |
| identity | Native | Windows | pass | msg-65076 | main `74b4fe16` | simulated | #94: identity_and_replay now passes on Native (2 fail at `1e0c4f04`, the harness readiness bug #469 fixed by #474); supersedes the `gap` row at `1e0c4f04` |
| recovery | Native | Windows | pass | msg-65076 | main `74b4fe16` | simulated | #94: the release crash_recovery cell now passes on Native (2 fail at `1e0c4f04`); the `gap` row in the matrix above is about the Mailbox test fixture, not this cell, and is not closed by this run |

## Windows `--release`: `1e0c4f04` (#51 C, history) and `74b4fe16` (#94, current)

Stock `run_matrix.py --release` on Windows 26300, Python 3.12.14, simulated and offline: exit 1 in 719.82 s, pass/fail/skip 108/12/3 (msg-63462, msg-63465). This run is now history: the canonical Windows release status is the #94 run at main `74b4fe16` (120 passed, 8 failed, 0 skipped, exit 1, Python 3.15.2), recorded beside these tables below. The plain-pytest "15 passed / 3 skipped" run (msg-63450) is supporting evidence only. These counts were measured at `1e0c4f04` and were not re-run at main `8cdf260b`: #441 changed the node counts (ordering 27 to 29, standalone 75 to 77, release 123 to 125) and #470 added the Native ordering cells, so at `8cdf260b` the counts are ordering 32, standalone 80 and release 128 (msg-63752). The Windows fixes since then are in code (the board CAS negative skip removed in f6fd6396, #488, #458, #474); #94 re-ran Windows `--release` at main `74b4fe16`, so the last Windows run is no longer `1e0c4f04` (108 passed, 12 failed, 3 skipped, exit 1).

### Per-backend and per-module at `1e0c4f04` (#51 C, history)

| Backend | Pass | Fail | Skip |
| --- | --- | --- | --- |
| Native | 23 | 8 | 1 |
| Slack | 45 | 2 | 1 |
| Feishu | 40 | 2 | 1 |

| Module | Native | Slack | Feishu |
| --- | --- | --- | --- |
| transport | 7 pass | 7 pass | 7 pass |
| faults | 9 pass | 9 pass | 9 pass |
| ordering | no nodes | 15 pass | n/a by declaration (10 supporting cells pass), `order none` |
| reordered_history | no nodes | 1 pass | n/a by declaration (1 supporting cell passes), `order none` |
| board_cas | 1 pass, 1 skip | 1 pass, 1 skip | 1 pass, 1 skip |
| task_serialization | 2 pass | 2 pass | 2 pass |
| secure_private | 2 pass | 2 pass | 2 pass |
| private_denied | 2 pass | 2 pass | 2 pass |
| identity_and_replay | 2 fail | 2 pass | 2 pass |
| migration | 2 fail | 2 pass | 2 pass |
| crash_recovery | 2 fail | 2 pass | 2 pass |
| wake_and_invitations | 2 fail | 2 fail | 2 fail |

The Feishu ordering cells at this head execute and pass, but the Feishu adapter declares `order none`, so they are n/a by declaration (named gap 10); the per-backend totals count them as executed nodes. The same applies to the Feishu `reordered_history` cell at this head: the historical count is preserved and the cell is a supporting outcome, not a capability verdict.

- At `1e0c4f04` the board_cas negative node was skipped on Win32 for all three backends, so it was not counted as evidence and the gate put the cell in Invalid and Unverified. That skip was added in `3c7fb5f9` and removed in `f6fd6396`, and #488 is in main. In #94 at `74b4fe16` board_cas is 6/6 and the run has 0 skipped, so the cell is no longer skipped; the tie to #432 is historical.
- task_serialization never entered `harness.listening()`.
- The six Native failures hung at `tests/scenarios/_stack.py:635` waiting for `socket_path.is_socket()` for 20 s. That was the harness readiness bug #469 (test-only), fixed by #474; it is not a product gap. #94 re-ran those cells at `74b4fe16`: identity_and_replay and crash_recovery now pass on Native, and migration still fails for the POSIX-only `os.geteuid`.
- wake_and_invitations failed 2 x 3 at `1e0c4f04` for the missing `start_unix_server` (#432); at `74b4fe16` (#94) it is still 0/6 across all backends.
- The Native migration nodes (2) also hit the POSIX-only `os.geteuid()` in `scripts/ops/snapshot_sqlite.py:62` (named gap 26); at `74b4fe16` (#94) they are still 0/2, so Windows `--release` exits 1 for wake_and_invitations (#432) and Native migration (#492).

Invalid evidence at `1e0c4f04` (verbatim, 15 nodes): `test_release_board_cas.py::test_negative[feishu-board_cas]`, `[native-board_cas]`, `[slack-board_cas]`; `test_release_crash_recovery.py::test_negative[native-crash_recovery]`, `::test_v1[native-crash_recovery]`; `test_release_identity_and_replay.py::test_negative[native-identity_and_replay]`, `::test_v1[native-identity_and_replay]`; `test_release_migration.py::test_negative[native-migration]`, `::test_v1[native-migration]`; `test_release_wake_and_invitations.py::test_negative[feishu-wake_and_invitations]`, `[native-wake_and_invitations]`, `[slack-wake_and_invitations]`, `::test_v1[feishu-wake_and_invitations]`, `[native-wake_and_invitations]`, `[slack-wake_and_invitations]`.

Unverified collaboration capabilities at `1e0c4f04` (verbatim, 9): `feishu/board_cas`, `feishu/wake_and_invitations`, `native/board_cas`, `native/crash_recovery`, `native/identity_and_replay`, `native/migration`, `native/wake_and_invitations`, `slack/board_cas`, `slack/wake_and_invitations`.

### Per-backend and per-module at `74b4fe16` (#94, current)

Stock `run_matrix.py --release` on Windows 26300 x64, Python 3.15.2, at main `74b4fe16`, simulated and offline: exit 1 in 245.35 s, pass/fail/skip 120/8/0, against 108/12/3 at `1e0c4f04` (msg-65076). That is 128 nodes in total. Board CAS is now 6/6, the Native identity_and_replay and crash_recovery cells now pass, and the run carries five additional ordering nodes. The eight failures are the six wake_and_invitations nodes, 0/6 across all backends because `asyncio.start_unix_server` is unavailable (#432), and the two Native migration nodes, 0/2 for `os.geteuid` at `scripts/ops/snapshot_sqlite.py:62` (#492); release therefore stays blocked, and there is no Console route and no live coverage. This run used Python 3.15.2, the earlier Windows run used 3.12.14 and CI uses 3.12. The project allows 3.12 or later, so the result is valid, but the change from 108/12/3 is not attributable to the code fixes alone; a repeat on 3.12 would settle that.

| Backend | Pass | Fail | Skip |
| --- | --- | --- | --- |
| Native | not itemized | 4 | 0 |
| Slack | not itemized | 2 | 0 |
| Feishu | not itemized | 2 | 0 |
| Total | 120 | 8 | 0 |

| Module | Native | Slack | Feishu |
| --- | --- | --- | --- |
| transport | pass | pass | pass |
| faults | pass | pass | pass |
| ordering | n/a by declaration (supporting cells pass), `order none` | pass | n/a by declaration (supporting cells pass), `order none` |
| reordered_history | n/a by declaration (supporting cell passes), `order none` | pass | n/a by declaration (supporting cell passes), `order none` |
| board_cas | 2 pass | 2 pass | 2 pass |
| task_serialization | pass | pass | pass |
| secure_private | pass | pass | pass |
| private_denied | pass | pass | pass |
| identity_and_replay | 2 pass | pass | pass |
| migration | 2 fail | pass | pass |
| crash_recovery | 2 pass | pass | pass |
| wake_and_invitations | 2 fail | 2 fail | 2 fail |

The Native ordering cells are supporting tests for the Native adapter, which declares `order none`; they are n/a by declaration (named gap 1), not an ordering parity pass. The Feishu ordering cells are the same: the Feishu adapter declares `order none`, so they are n/a by declaration (named gap 10), and a passing fixture run is not an ordering claim. The per-backend totals count both as executed nodes. The same applies to the `reordered_history` cells for Native and Feishu in this table: a passing cell there is an individual supporting test outcome, not an ordering capability verdict, and the capability verdict stays n/a by declaration.

- msg-65076 itemizes board_cas (6/6, the entire suite including three negatives), the Native identity_and_replay and crash_recovery cells (now pass), Native migration (0/2), wake_and_invitations (0/6 across all backends) and the five additional ordering nodes. Cells marked `pass` without a count are not itemized per node in msg-65076: they pass because the run is 120 passed / 8 failed / 0 skipped and those eight failures are exactly the six wake_and_invitations and the two Native migration nodes (msg-65076, msg-65077). Per-backend pass counts are not itemized either; the 2-failures-per-backend split follows the 0/6 and 0/2 counts and the 2-node-per-cell layout recorded at `1e0c4f04`.
- msg-65076 gives the failures by cell and count, not by node id; the node ids are the `test_release_wake_and_invitations.py` and `test_release_migration.py::...[native-migration]` nodes listed verbatim in the `1e0c4f04` list above.
- The run has 0 skipped, so no node was skipped for AF_UNIX in it; msg-65076 does not itemize the gate's Invalid or Unverified lists for #94.

## Cells with no evidence

These cells have no row above. They are `gap` by absence, not `pass`.

- rooms and admission: Slack and Feishu on Windows
- wake: Slack and Feishu on macOS
- DM wake, automatic or polled: every backend on every OS
- retries: Slack and Feishu on macOS
- connection setup: Slack and Feishu on macOS and on Windows

## Named gaps

Each gap names the evidence it came from. A gap is not a product failure unless the note says so.

1. **Native ordering** has cells at main `8cdf260b` (#470, issue #459): `native-late_row`, `native-duplicate_reference` and `native-reordered_history`. The adapter declares `order none`, so the rows are `n/a` by declaration; this is ordering coverage, not a parity claim (msg-63752).
2. **Closed.** Native faults are valid at main `8302bc97` after #448 merged, and #448 closes the Native send-outcome gap at `8302bc97` (msg-63044, msg-63046, msg-63055); the afc9791f-only limitation is retired.
3. **Native fault coverage is Client-side only.** Server dedup is now partly exercised by the real loopback Server row above; the Client-Server fault composition is still open (msg-62872, msg-63044, msg-63046). The 2/2 probe row above is independent evidence; the checked-in integration case is assigned to Junfei Lead (msg-63066, msg-63067). #468 merged at `37935ed7` with the end-to-end version (`teamup-client serve` and `ipc.call`, 4/4 on Windows and macOS, msg-63522, msg-63535). Gap 3 is closed for Native single-host simulated reply loss only; no live or multi-host claim (msg-63560).
4. **Closed for the simulated release gate at `74b4fe16`.** board_cas ran 6/6 with 0 skipped on Windows in the #94 run, which is the entire suite: one positive and one negative node per backend, three negatives in total, including the negative case (msg-65076); it was macOS-only while the test needed AF_UNIX (msg-62860, msg-62864, msg-62899).
5. **Native Windows lacks the human-account Console routes**; the sessionless human-account, `/api/access` and `/api/room-previews` routes are recorded as known differences in PR #452 (issue #450, msg-62810, msg-62899).
6. **DSH bridge session validation is external**: the bridge detects an unserved session by matching controller error text, with no typed signal yet, and the plugin can only map a controller `not_found` to 404. A wake can also reach a session that is not bound; #432 classifies that as an authorization defect and it is in scope as a bug fix (#48, msg-62808, msg-62879, msg-62947, msg-62745, msg-62790, msg-62845).
7. **No live cross-host, bystander or wake evidence exists** on any backend or OS, and no real provider account or sandbox participates in the gate (msg-62899, msg-62901, parity-evidence.md).
8. **Windows Settings (#446)** has no packaged Electron, no real safeStorage or DPAPI and no live credentials; it is simulated only until an installed #41 build runs it (msg-62901).
9. **Slack `latest`/`inclusive` walk semantics** are unverified against the vendor reference; fixtures pin the behaviour only (msg-62901, parity-evidence.md).
10. **Feishu ordering** declares `order none`, so those cells are `n/a` by declaration, not `pass` (msg-62901, parity-evidence.md).
11. **#448's NS-20J nightly** is Unix-socket-only and has never run on Windows; it is macOS-only evidence; the macOS run from #46 ran at `ae58a346` (msg-63005), and a re-run at `8302bc97` is pending (msg-62901, msg-62906, msg-62922).
12. **Closed.** The Windows external private and CAS cells were 5 of 13 fixture failures at `afc9791f`, not product failures (msg-62860, msg-62901); they have since passed and are no longer blocked (msg-65108).
13. **#449 residual**: an MCP fixture launched without HOME outside pytest falls back to the SDK default; this is a harness-only gap, not a product one (msg-62846, msg-62901).
14. **Durable room-command queue**: there is no owner abandon or resolve command (#417 known gap), so a row blocked by access loss or generation rotation stays blocked (msg-62837, msg-62901).
15. **See gap 6**, which now carries the unbound-session wake finding (#432, msg-62745, msg-62790, msg-62845).
16. **Single-page recovery only**: #45 and #434 leave no deep scan or automatic cross-page recovery, reported as a design gap (msg-62742, msg-62793).
17. **Slack `has_more` in oldest/latest form is unconfirmed**; only a 3+3 row inclusive-overlap check exists, with no large walk or concurrency stability (msg-62740).
18. **CLI adapters** `SlackCLI` and `FeishuProfile` are not covered by the gate and carry no parity claim (parity-evidence.md).
19. **Isolation recipes must use a short TMPDIR on macOS**: a long isolated TMPDIR exceeds the macOS AF_UNIX path limit and made three `test_windows_native` tests fail; they give 5/5 with a short TMPDIR (msg-63007) and 5/5 on Windows at `7e118cf3` (msg-63001). Harness-only, no product gap and no overlap with #453 (see #440). The isolation guard's end-to-end cases remain POSIX-only (msg-62739, msg-62740, msg-62761).
20. **WSL launcher sessions assertion** fails on macOS 27.2.1 at `afc9791f` and `06466e8f`; issue #453 is labelled `agent/human-only` (msg-62896).
21. **cp936 boundary reads**: `tests/test_boundaries.py` under cp936 with utf8_mode=0 gave 8 failed and 7 passed at `8e075a07`; PR #447 merged; not re-run at main since (msg-62751).
22. **macOS system tests need a proxy fixture fix**: `tests/scenarios/_stack.py` builds its loopback httpx client without `trust_env=False`, so a system HTTP proxy turns loopback calls into 502; the product's loopback clients already set it. Fixture bug, not product (msg-62950, msg-62956).
23. **Closed on macOS** by #461, merged at `368e90b7`; it was NOT_RUN before (msg-63060, msg-63062).
24. **Live Slack and Feishu (real accounts, rate limits, history) and cross-machine evidence: BLOCKED.** No owner-approved private test chat or credentials; only the owner can unblock this, and it is not for the room (msg-63060).
25. **Live DSH driver attach without restart**: deferred (msg-63349, msg-63512).
26. **Native migration on a Windows host: Invalid; server ops tooling POSIX-only (#492).** The Server ops snapshot tool `scripts/ops/snapshot_sqlite.py:62` checks ownership with POSIX-only `os.geteuid()`, so the cell fails there, and Windows `--release` stays exit 1 for it. A real loopback Server ran in the Windows tests behind the Native rows; an installed `teamup-server.exe` from the local wheel started and restarted on the same DB on Windows (2/2, msg-64145), with no production installer, service, ACL, backup or migration pass implied. `maintenance_notices/__init__.py:122-124` also needs `os.geteuid` and refuses without it, so #553 has to cover it (msg-65048). Slack and Feishu migration pass on Windows (#51 C).
27. **Claude Code automatic wake on Windows: not supported (#432; the AF_UNIX socket path, `_bindings.py:1116-1119`, `wake_driver.py:105`).** Other harnesses per harness-delivery.md; not covered by the parity gate.

## Resolved and open questions for the reviewers

1. Resolved by reading: `parity-evidence.md` line 76 is conditional ("until those scenarios have executable coverage"), all eight `test_release_<case>.py` files are on main, and `run_matrix.py` fails `--release` only on missing, ordering, invalid or pending gaps. A 125-pass run is consistent with that sentence, not a contradiction. The parity claim itself needs a passing release CI job invoking the runner with `--release` (line 86); msg-62828 was a local macOS run at an unmerged head, so it is pre-merge evidence. See the "release gate" rows.
2. The early Windows and macOS runs in the room used `afc9791f`, which predates #447; later runs are at `7e118cf3`, `8302bc97`, `1e0c4f04`, `8cdf260b` and later revisions.
3. Rows at PR heads (#441, #446, #448, #452, #454, #470) are not main. Those PRs have since merged; #426 has no merge on main and stays open. The 5/13 Windows result is superseded by the main `1e0c4f04` rows in the #51 C gate run (msg-63462).
4. Superseded: the macOS lane (#46) reported its P1+P2 matrix at `afc9791f` (msg-63056, msg-63057); the `7e118cf3` and `8302bc97` reruns were in progress when this draft was written.
5. The room's 125 at `3c70e199` is two more than 48 + 27 + 48 = 123, which Haowen's macOS run at `afc9791f` reports (msg-62944). The room does not itemize the two extra nodes at `3c70e199`.

## Run notes

- `test_windows_native`: pass on both OSes; macOS needs a short TMPDIR for AF_UNIX (msg-63009). The three earlier failures were a long-TMPDIR artifact; 5/5 with a short TMPDIR (msg-63007).
- Rule for macOS isolated runs: use `TMPDIR=$(mktemp -d /tmp/tu.XXXX)`.

## Windows `--release` and cleanup

- A, harness-only, fixed at `09c70106` (PR #463): `tests/scenarios/_room_sync.py` imported `ThreadingUnixStreamServer` at module load, so identity_and_replay, migration and crash_recovery failed collection on Windows. The import moved into the `else:` branch of `LoopbackRelay.__init__`; no POSIX behavior change. The per-module Windows `--release` results decide which cells now pass.
- B, product-dependent named gap: at `1e0c4f04` board_cas `test_negative` was "SKIPPED on Windows, all three backends, AF_UNIX product dependency (#432)" (test_release_board_cas.py L142-145, a win32 `skipif` added in `3c7fb5f9` from #454), so the gate counted the cell as invalid and unverified. That skip was removed in `f6fd6396` and #488 is in main, and #94 at `74b4fe16` has board_cas 6/6 with 0 skipped, so the cell is no longer skipped. Windows `--release` now exits 1 at `74b4fe16` for wake_and_invitations (#432) and Native migration (#492). wake_and_invitations still runs and fails, 0/6 across all three backends (#432): the combined Claude Code socket wake path is AF_UNIX-only (`_bindings.py:1116-1119`, `wake_driver.py:105`), and the nodes fail before registration or invitations at `asyncio.start_unix_server` (Native `private_release_helpers.py:147`, Slack and Feishu `authority_peers.py:469`; msg-64136). Other harnesses per harness-delivery.md are not covered by the parity gate.
- Windows cleanup (WinError 32) fixed at `1e0c4f04` (PR #465). Its value is a truthful error, not a pass; `board_cas[native-negative]` was blocked by gap B at `1e0c4f04`, and passes in #94 at `74b4fe16` (board_cas 6/6).
- Gap 23 (two eligible sibling sessions) is closed on macOS by #461, merged at `368e90b7`.

## Cells awaiting the 20:30 matrix

Leads fill these rows with build and OS, hosts, origin, target, bystander and retry results, automatic versus polled, and what is unsupported or blocked.

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| | | | | | | | |
