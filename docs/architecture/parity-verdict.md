# Collaboration parity verdict (draft)

**Status: draft.** No parity claim exists until a passing `run_matrix.py --release` CI job runs on main. This document records, for every capability, backend and OS, whether parity is reached and on what evidence. It does not claim parity where the evidence is simulated. The [parity target](collaboration-parity-v1.md) and the [parity evidence](parity-evidence.md) documents remain the contracts; this page is the verdict over today's evidence.

Sources: the TeamUp Backend Design room from msg-62736 to msg-63052, and `docs/architecture/parity-evidence.md`. Main is `8302bc97` at the time of writing.

## How to read a row

- Rows are capability x backend (Native, Slack, Feishu) x OS (macOS, Windows). A row with OS `CI/Linux` came from a CI job.
- `Verdict` is one of `pass`, `fail`, `gap`, `blocked`, `n/a`, `pending-merge`. `pending-merge` is a pass observed at an unmerged head whose CI is not green; it is not a pass on main.
- `Revision` is the commit the evidence was produced at. A PR head is not main; those rows say so and are pending that PR's merge.
- `Kind` is `simulated` (MockTransport, offline fixture, fake adapter or in-memory fake), `live` (real provider, installed build, real harness or second host) or `none` (no evidence exists).
- A diagnostic run never counts as parity. The 10/10 run with a widened environment in msg-62860 is recorded as a `gap`.
- Where rows for one cell disagree, the note says why. The row at the most recent revision is the current one; an unmerged PR head does not replace a main row until it merges.
- Leads fill the open cells from the 20:30 matrix.

## Matrix

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| identity | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | identity_and_replay positive and negative nodes in an aggregate `--release` run of 125; Contract job failed at 3c70e199; re-run at the merge commit |
| identity | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; no live provider account; Contract job failed at 3c70e199; re-run at the merge commit |
| identity | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; no live provider account; Contract job failed at 3c70e199; re-run at the merge commit |
| rooms and admission | Native | macOS | pass | msg-62810, msg-62814 | main `afc9791f` | simulated | The macOS console already routes all seven member-scoped routes; read-only confirmation, nothing run |
| rooms and admission | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | wake_and_invitations nodes: acceptance, revocation, consent recheck; not wake delivery; Contract job failed at 3c70e199; re-run at the merge commit |
| rooms and admission | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; invitation admission only; Contract job failed at 3c70e199; re-run at the merge commit |
| rooms and admission | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; invitation admission only; Contract job failed at 3c70e199; re-run at the merge commit |
| rooms and admission | Native | Windows | gap | issue #450, PR #452 | main `afc9791f` | simulated | Seven member-scoped Console routes return 404; #452 is docs-only and unmerged |
| boards | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | board_cas positive and negative nodes in the aggregate run; Contract job failed at 3c70e199; re-run at the merge commit |
| boards | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| boards | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| boards | Native | Windows | pass | msg-62860, msg-62864 | main `afc9791f` | simulated | Positive board CAS passes; single host, synthetic sessions |
| boards | Native | Windows | gap | msg-62860, msg-62864 | main `afc9791f` | simulated | Negative CAS needs AF_UNIX, which Windows lacks; covered on macOS only |
| boards | Native | Windows | pending-merge | msg-62913 | PR #454 `3c7fb5f9`, unmerged | simulated | Pre-merge: positive CAS 3/3; the three handoff CAS cases skip for AF_UNIX; unmerged head, re-run at the merge commit |
| boards | Slack | Windows | blocked | msg-62860 | main `afc9791f` | simulated | Positive CAS is among 13 stock fixture failures (WinError 10106); rerun after #454 |
| boards | Feishu | Windows | blocked | msg-62860 | main `afc9791f` | simulated | Same fixture block; no product failure claimed |
| tasks | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | task_serialization nodes in the aggregate run; Contract job failed at 3c70e199; re-run at the merge commit |
| tasks | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| tasks | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| DMs and privacy | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | secure_private and private_denied nodes in the aggregate run; Contract job failed at 3c70e199; re-run at the merge commit |
| DMs and privacy | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; zero group I/O asserted; Contract job failed at 3c70e199; re-run at the merge commit |
| DMs and privacy | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; zero group I/O asserted; Contract job failed at 3c70e199; re-run at the merge commit |
| DMs and privacy | Native | Windows | pass | msg-62860, msg-62864 | main `afc9791f` | simulated | Both private pairs pass; single host, synthetic sessions, no live transport |
| DMs and privacy | Native | Windows | pending-merge | msg-62913 | PR #454 `3c7fb5f9`, unmerged | simulated | Pre-merge: private tests 12/12 under cp936 with utf8_mode=0; unmerged head, re-run at the merge commit |
| DMs and privacy | Slack | Windows | blocked | msg-62860, msg-62864 | main `afc9791f` | simulated | Stock release set 5 passed, 13 failed; authority startup WinError 10106; rerun after #454 |
| DMs and privacy | Feishu | Windows | blocked | msg-62860, msg-62864 | main `afc9791f` | simulated | Same 13 stock failures; the fixture child lacks SYSTEMROOT |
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
| retries | Slack | Windows | blocked | msg-62806 | main `afc9791f` | simulated | The original designated-window fixture fails with WinError 3 on `/tmp`; a temporary copy passed 2; fixture failure, rerun after #454 |
| retries | Feishu | Windows | blocked | msg-62806 | main `afc9791f` | simulated | Same original-fixture failure; fixed in PR #454; fixture failure, rerun after #454 |
| retries | Slack | Windows | pending-merge | msg-62913 | PR #454 `3c7fb5f9`, unmerged | simulated | Window Slack 100 passed; no duplicate post after a lost receipt; unmerged head, re-run at the merge commit |
| retries | Feishu | Windows | pending-merge | msg-62913 | PR #454 `3c7fb5f9`, unmerged | simulated | Window Feishu 50 passed; no duplicate post after a lost receipt; unmerged head, re-run at the merge commit |
| retries | Slack | CI/Linux | fail | msg-62912, msg-62915 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Contract job: `test_designated_window[slack-100]` expected cursor 0 and got 1; confirmed #441 fixture regression (msg-62986); fixture fix at a28d8ca7, CI re-run pending |
| faults | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | All 48 transport nodes in the aggregate `--release` run of 125; Contract job failed at 3c70e199; re-run at the merge commit |
| faults | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; no live provider or real rate limit; Contract job failed at 3c70e199; re-run at the merge commit |
| faults | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; no live provider or real rate limit; Contract job failed at 3c70e199; re-run at the merge commit |
| faults | Native | Windows | gap | msg-62872 | main `afc9791f` | simulated | Native faults cover Client retry and reservation only; Server-side dedup is not exercised |
| ordering | Native | macOS | gap | msg-62832, msg-62843 | main `afc9791f` | simulated | No native ordering evidence kind; the #417 fixture is required; #417 has no ordering kind and `ORDERING_PROVIDERS` is Slack and Feishu only (msg-63044, msg-63046) |
| ordering | Native | Windows | gap | msg-62832, msg-62843 | main `afc9791f` | simulated | Same named gap; must not be reported as parity; #417 has no ordering kind and `ORDERING_PROVIDERS` is Slack and Feishu only (msg-63044, msg-63046) |
| ordering | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Standalone gate 77 passed, including early_end_without_head; Contract job failed at 3c70e199; re-run at the merge commit |
| ordering | Slack | Windows | pass | msg-62799 | main `afc9791f` | simulated | 25 external ordering cases; synthetic transports, subprocess and external network blocked |
| ordering | Slack | macOS | gap | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | The `latest`/`inclusive` walk is unverified against the vendor reference; fixtures pin behaviour only |
| ordering | Slack | Windows | gap | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | Same vendor-semantics gap; no recorded real response |
| ordering | Feishu | macOS | n/a | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | The adapter declares `order none`; status reports ordering unsupported |
| ordering | Feishu | Windows | n/a | msg-62901, parity-evidence.md | main `7e118cf3` | simulated | Same declaration; the gate's Feishu cells pin the best-effort head, not an ordering claim |
| recovery | Native | macOS | pass | msg-62761 | main `ab08a125` | simulated | `test_release_crash_recovery` 6 passed with `env -i` and a throwaway HOME |
| recovery | Native | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | migration and crash_recovery cells inside the aggregate run; per-cell not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| recovery | Slack | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| recovery | Feishu | macOS | pending-merge | msg-62828 | PR #441 `a28d8ca7`, unmerged (measured at `3c70e199`; fixture fix pushed, lock follow-up pending) | simulated | Same aggregate run; per-cell counts not itemized; Contract job failed at 3c70e199; re-run at the merge commit |
| recovery | Native | macOS | gap | msg-62837, msg-62901 | main `afc9791f` | simulated | The durable room-command queue has no owner abandon or resolve command; blocked rows stay blocked |
| recovery | Native | Windows | gap | parity-evidence.md | main `7e118cf3` | simulated | The native fault composition is a Mailbox test fixture; production native does not use the Mailbox |
| connection setup | Native | Windows | fail | msg-62765 | main `8e075a07` | simulated | `settings.cjs` second waiter returns a stopped endpoint; stale returns 0/1/3 for N=1,2,4 |
| connection setup | Native | Windows | pending-merge | msg-62779, msg-62809 | PR #446 `a3541d8b`, unmerged | simulated | Rerun: 0/0/0 stale returns, all switched callers rejected, one launch per case; unmerged head, re-run at the merge commit |
| connection setup | Native | Windows | pending-merge | msg-62771, msg-62783 | PR #446 `a3541d8b`, unmerged | simulated | 110 Node and 18 Python isolated; no packaged Electron, real safeStorage, live credentials or cross-host; unmerged head, re-run at the merge commit |
| connection setup | Native | Windows | gap | msg-62901, msg-62749 | main `8e075a07` | simulated | Simulated only until an installed #41 build runs it; saved-profile recovery and real helper operation untested |
| connection setup | Native | macOS | blocked | msg-62753, msg-62773 | main `afc9791f` | none | No approved isolated macOS environment or matrix; App 0.4.1 excluded; the Haowen lane has not started |

| wake | Native | macOS, Windows | gap | #48, msg-62947 | main `7e118cf3` | none | The DSH bridge detects an unserved session by matching controller error text; no typed signal exists yet; external dependency |
| harness (cross-component) | Native | macOS | blocked | msg-62956 | main `7e118cf3` | none | `tests/system/test_cross_component.py::test_register_room_message_notice_ack` fails when a system HTTP proxy is set: `tests/scenarios/_stack.py` builds its loopback httpx client without `trust_env=False`; fixture bug, the product's loopback clients already set it; test-only fix pending |
| faults | Native | Windows | pass | msg-62932, msg-62937, msg-62942, msg-62973, msg-62977, msg-63044 | main `8302bc97` (PR #448, merged) | simulated | The malformed-401 mapping found at b820b604 is fixed and merged; residual: publish_board and the membership kinds have independent probe evidence only, no checked-in durable case (msg-62974) |
| retries | Native | Windows | pass | msg-62977, msg-62982, msg-63044 | main `8302bc97` (PR #448, merged) | simulated | Junfei Lead's durable oracle: 32/32 plus 12/12 membership = 44/44 across 11 command kinds, one operation ID and one effect; the 44 probes are independent evidence, and publish_board and the membership kinds have no checked-in durable case |
| release gate | all | macOS | pass | msg-62944 | main `afc9791f` | simulated | Local isolated run: `run_matrix.py --release` 123 passed (48 transport + 27 ordering + 48 release); not a CI job |
| release gate | all | CI/Linux | gap | parity-evidence.md L83 | main `7e118cf3` | none | Release CI job on main: none yet; a parity claim requires a passing release CI job invoking the runner with `--release` |

| faults | Native | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Native 9/9; `test_v1[native-disconnect]` distinguishes not_sent from outcome_unknown and `test_v1[native-restart_retry]` covers command_not_sent, generation block, no automatic resend on unknown and same-operation recovery; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| faults | Slack | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Slack 9/9; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| faults | Feishu | Windows | pass | msg-63044 | main `8302bc97` | simulated | test_faults 27/27, Feishu 9/9; MockTransport; transport was also 7/7 at `7e118cf3` (msg-63001, msg-63017) |
| ordering | Slack | Windows | pass | msg-63001, msg-63017 | main `7e118cf3` | simulated | Ordering Slack 15/15 |
| ordering | Feishu | Windows | n/a | msg-63001, msg-63017 | main `7e118cf3` | simulated | 10/10 under `order none`; n/a by declaration |
| faults | all | macOS | pending-merge | msg-63005 | PR #448 `ae58a346` (now merged as `8302bc97`; not re-run there) | simulated | test_faults 27/27 (9 per backend); Native NS-20J 1/1 and upstream send errors 72/72; the macOS requirement for #448 is met |

| retries | Native | Windows | pass | msg-63044 | main `8302bc97` | simulated | Server-side: `tests/server/src/teamup_server/test_room_commands_http.py::test_durable_send_checks_actor_and_replays_without_a_second_message` passed on a real loopback Server (wrong actor denied, same receipt, one reader-visible message); this partly addresses gap 3 |
## Cells with no evidence

These cells have no row above. They are `gap` by absence, not `pass`.

- identity: Native, Slack and Feishu on Windows
- rooms and admission: Slack and Feishu on Windows
- tasks: Native, Slack and Feishu on Windows
- wake: Slack and Feishu on macOS
- DM wake, automatic or polled: every backend on every OS
- retries: Slack and Feishu on macOS
- connection setup: Slack and Feishu on macOS and on Windows

## Named gaps

Each gap names the evidence it came from. A gap is not a product failure unless the note says so.

1. **Native ordering** is pending the #417 fixture; there is no native ordering evidence kind (msg-62832, msg-62843, msg-62899).
2. **Closed.** Native faults are valid at main `8302bc97` after #448 merged (msg-63044, msg-63046); the afc9791f-only limitation is retired.
3. **Native fault coverage is Client-side only.** Server dedup is now partly exercised by the real loopback Server row above; the Client-Server fault composition is still open (msg-62872, msg-63044, msg-63046).
4. **AF_UNIX negative CAS is macOS-only**; Windows lacks AF_UNIX (msg-62860, msg-62864, msg-62899).
5. **Native Windows lacks the human-account Console routes**; the sessionless human-account, `/api/access` and `/api/room-previews` routes are recorded as known differences in PR #452 (issue #450, msg-62810, msg-62899).
6. **DSH bridge session validation is external**: the bridge detects an unserved session by matching controller error text, with no typed signal yet, and the plugin can only map a controller `not_found` to 404. A wake can also reach a session that is not bound; #432 classifies that as an authorization defect and it is in scope as a bug fix (#48, msg-62808, msg-62879, msg-62947, msg-62745, msg-62790, msg-62845).
7. **No live cross-host, bystander or wake evidence exists** on any backend or OS, and no real provider account or sandbox participates in the gate (msg-62899, msg-62901, parity-evidence.md).
8. **Windows Settings (#446)** has no packaged Electron, no real safeStorage or DPAPI and no live credentials; it is simulated only until an installed #41 build runs it (msg-62901).
9. **Slack `latest`/`inclusive` walk semantics** are unverified against the vendor reference; fixtures pin the behaviour only (msg-62901, parity-evidence.md).
10. **Feishu ordering** declares `order none`, so those cells are `n/a` by declaration, not `pass` (msg-62901, parity-evidence.md).
11. **#448's NS-20J nightly** is Unix-socket-only and has never run on Windows; it is macOS-only evidence, and the macOS run from #46 is still pending (msg-62901, msg-62906, msg-62922).
12. **Windows external private and CAS cells**: 5 of 13 at `afc9791f` are fixture failures, so they are blocked and rerun after #454, not product failures (msg-62860, msg-62901).
13. **#449 residual**: an MCP fixture launched without HOME outside pytest falls back to the SDK default; this is a harness-only gap, not a product one (msg-62846, msg-62901).
14. **Durable room-command queue**: there is no owner abandon or resolve command (#417 known gap), so a row blocked by access loss or generation rotation stays blocked (msg-62837, msg-62901).
15. **See gap 6**, which now carries the unbound-session wake finding (#432, msg-62745, msg-62790, msg-62845).
16. **Single-page recovery only**: #45 and #434 leave no deep scan or automatic cross-page recovery, reported as a design gap (msg-62742, msg-62793).
17. **Slack `has_more` in oldest/latest form is unconfirmed**; only a 3+3 row inclusive-overlap check exists, with no large walk or concurrency stability (msg-62740).
18. **CLI adapters** `SlackCLI` and `FeishuProfile` are not covered by the gate and carry no parity claim (parity-evidence.md).
19. **Isolation recipes must use a short TMPDIR on macOS**: a long isolated TMPDIR exceeds the macOS AF_UNIX path limit and made three `test_windows_native` tests fail; they give 5/5 with a short TMPDIR (msg-63007) and 5/5 on Windows at `7e118cf3` (msg-63001). Harness-only, no product gap and no overlap with #453 (see #440). The isolation guard's end-to-end cases remain POSIX-only (msg-62739, msg-62740, msg-62761).
20. **WSL launcher sessions assertion** fails on macOS 27.2.1 at `afc9791f` and `06466e8f`; issue #453 is labelled `agent/human-only` (msg-62896).
21. **cp936 boundary reads**: `tests/test_boundaries.py` under cp936 with utf8_mode=0 gave 8 failed and 7 passed at `8e075a07`; PR #447 merged; main is now `7e118cf3` (msg-62751).
22. **macOS system tests need a proxy fixture fix**: `tests/scenarios/_stack.py` builds its loopback httpx client without `trust_env=False`, so a system HTTP proxy turns loopback calls into 502; the product's loopback clients already set it. Fixture bug, not product (msg-62950, msg-62956).

## Resolved and open questions for the reviewers

1. Resolved by reading: `parity-evidence.md` line 73 is conditional ("until those scenarios have executable coverage"), all eight `test_release_<case>.py` files are on main, and `run_matrix.py` fails `--release` only on missing, ordering, invalid or pending gaps. A 125-pass run is consistent with that sentence, not a contradiction. The parity claim itself needs a passing release CI job invoking the runner with `--release` (line 83); msg-62828 was a local macOS run at an unmerged head, so it is pre-merge evidence. See the "release gate" rows.
2. Every Windows and macOS run in the room used `afc9791f`, which predates #447. Main is `7e118cf3`.
3. Rows at PR heads (#441, #446, #448, #452, #454) are not main. The lead's merge order is #447, then #446, then #426; after #426 lands, the stock Windows rerun replaces the 5/13 result.
4. The macOS connection-setup lane (Haowen, #46) had not started when this draft was written.
5. The room's 125 at `3c70e199` is two more than 48 + 27 + 48 = 123, which Haowen's macOS run at `afc9791f` reports (msg-62944). The room does not itemize the two extra nodes at `3c70e199`.

## Run notes

- `test_windows_native`: pass on both OSes; macOS needs a short TMPDIR for AF_UNIX (msg-63009). The three earlier failures were a long-TMPDIR artifact; 5/5 with a short TMPDIR (msg-63007).
- Rule for macOS isolated runs: use `TMPDIR=$(mktemp -d /tmp/tu.XXXX)`.

## Cells awaiting the 20:30 matrix

Leads fill these rows with build and OS, hosts, origin, target, bystander and retry results, automatic versus polled, and what is unsupported or blocked.

| Capability | Backend | OS | Verdict | Evidence | Revision | Kind | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| | | | | | | | |
