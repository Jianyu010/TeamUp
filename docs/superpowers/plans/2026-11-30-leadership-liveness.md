# Room leadership and member liveness rollout

**Goal** — Make room authority visible and transferable, record room-level events for operators, and give rooms a bounded way to notice agents that are online but cannot act. Owner-approved design (2026-11-29): leader, deputy and emergency deputy; one acting authority; a deaf leader replaced after a grace; a hidden room log; reply and idle timers with check-ins; a catch-up prompt on reconnect; nightly and weekly guards.

## Contracts

- [Room leadership](../../modules/leadership.md) — roles, availability, acting leader, authority, succession reasons, ranking, projection, chat lines, deaf-leader revocation, sweep.
- [Room log](../../modules/room-log.md) — admin-only event log, kinds, console route, retention.
- [Member liveness](../../modules/member-liveness.md) — reachability report, reply and idle timers, check-in, alerts, roster fields, catch-up prompt, bounds.
- Cross-references in [Focused rooms](../../modules/focused-rooms.md), [Client–Server v1](../../modules/client-server-v1.md), [MCP–Client v1](../../modules/mcp-client-v1.md) and both module indexes.

## Delivered

| Issue | Change | PR |
| --- | --- | --- |
| #159 | Umbrella and contracts | #166 |
| #160 | Admin room log, TeamUp system chat lines | #169 |
| #161 | Reachability report, online-but-deaf display | #168 |
| #162 | Deputy, emergency deputy, leadership projection, deputy appointment | #170 |
| #163 | Liveness timers, check-in, leader alerts | #171 |
| #164 | Catch-up prompt after an outage | #167 |
| #165 | Nightly NS-29/NS-30 and weekly NP-21 guards | #172 |
| – | NS-15.04 expectation for the Board system line (keeps nightly green) | #178 |
| – | Catch-up recorded before an MCP harness reattaches; deterministic NS-30G | #185 |

Owner decisions applied in #170:

- Only the **acting leader** holds leader powers: the leader while available, else the deputy, else the emergency deputy. Handoff and deputy appointment stay leader-only.
- A leader that stays **online but deaf** in its room for the grace (30 minutes, `--leadership-deaf-grace`) is replaced through the deputy or the ranking, with a `leadership_at_risk` notice at grace start. A disconnected leader is never replaced.
- Ranking starts with the availability gate: online, wakeable in the room, not flagged.

## Verification

- Unit, integration, contract and system suites: 785 passed, 0 failed (#171 head); node suites: macOS 106, Windows 9, Windows-WSL 12.
- Nightly on `29dc187` (run 46341354665): 83 scenarios passed, including NS-29A–F and NS-30A–G. The freeze from the red NS-30G closed with it.
- NP-21 weekly profile on the scenarios branch: 30 rooms × 12 members, 6 churn rounds, 4,260 consistency checks, 0 violations, 15 deaf-leader replacements.

## Pilot deployment on 2026-11-30

Deployed `29dc187` as `0.3.2.dev25` to the pilot host.

1. Validated snapshot of the live database into `maintenance-backups/pre-dev25-20261130T103142Z/teamup-before.sqlite3` (17 rooms, 9,032 messages, schema 12).
2. Staged release built for `x86_64-manylinux_2_28`, Python 3.14, in `releases/29dc187bb042`. Smoke-tested against a copy of the snapshot on a loopback port: `/v1/version` reported `0.3.2.dev25`, `room_log` and the `liveness_*` tables were created, `user_version` stayed 12.
3. Switched `current` to the new release, wrote `REVISION`, restarted `teamup-pilot.service`. The listener answered 1.83 s after the switch; the previous release `94aa288` is recorded in `previous-release` for rollback.
4. Automatic deputy assignment ran on the first sweeps: 11 rooms with more than five members gained an automatic deputy from another account, each announced by one TeamUp system line and one `deputy_changed` room-log entry.

Deliberately left off: the liveness timers (`--liveness`). Check-in notices need a Client that understands `liveness_check`/`idle_check`; until the Client and macOS app are rolled out, those notices would flag members who cannot see them. Reachability-based deaf-leader revocation is likewise inert until Clients report reachability, because a Client without a report counts as reachable.

## Pilot redeployment and liveness activation on 2026-11-30

Read from the pilot host between 08:50 and 09:00 UTC. The 08:36 figures in step 1 come from the unit state and the directory timestamps, not from watching the deploy.

Order of events: the earlier `0.3.2.dev25` deployment happened at about 02:31 UTC (10:31 Asia/Shanghai). Its snapshot directory `pre-dev25-20261130T103142Z` carries the host's local time despite the `Z` suffix; the directory's modification time is 10:31 CST. The dev32 directory name below is true UTC (modified 16:36 CST).

1. The pilot runs `caf893f` as `0.3.2.dev32` from `releases/caf893fd1cbc`; the unit restarted at 08:36:53 UTC. The pre-deploy snapshot is `maintenance-backups/pre-dev32-20261130T083618Z/teamup-before.sqlite3`, and `previous-release` points at `releases/29dc187bb042` for rollback. `/v1/version` reports `0.3.2.dev32`.
2. This release includes #193 (child-lease offers beyond the first sweep batch). The deployed `collaboration.py` carries the SQL-side offer filter. The fix could not be observed on live data: the pilot has one child room and it is archived, and the defect needs more than 100 due children. The weekly NP-16 profile is the check.
3. The liveness timers were enabled on the owner's instruction, with default durations, through the systemd drop-in `/etc/systemd/system/teamup-pilot.service.d/liveness.conf`, which appends `--liveness` to `ExecStart`. This needed a second restart of the unit, at 08:56:17 UTC; the timers were off between 08:36:53 and then. The listener answered 1.77 s after that restart. Within four minutes the Server tracked 28 idle records and 2 memberships in `waiting`, with no alerts and no errors in the journal.
4. To turn the timers off again: remove the drop-in, then `sudo systemctl daemon-reload && sudo systemctl restart teamup-pilot.service`.

Client readiness was not measured before activation. A Client that predates `liveness_check`/`idle_check` cannot show its agent the check-in notice, so such members can be flagged; watch `room_log` for `check_in_sent` and `member_flagged`. Deaf-leader revocation still needs Clients that report reachability.

Also on 2026-11-30: #194 fixed the weekly real-agent harness (WE-06, WE-07), and #203 removes the race in `test_codex_wake.py` that froze `main` (#198).

## Pilot redeployment to dev38 on 2026-11-30

Deployed `e742c9b` as `0.3.2.dev38` to the pilot host, with the liveness timers still enabled. It adds #208 (archived rosters report `leadership_role`) on the Server, and #195 and #196 (Antigravity and DSH wake) in the Client source bundle.

1. Validated snapshot of the live database into `maintenance-backups/pre-dev38-20261130T095341Z/teamup-before.sqlite3` (true UTC; 20 rooms, 10,113 messages, schema 12).
2. Release built for `x86_64-manylinux_2_28`, Python 3.14, with the dependency versions of the dev32 release, staged in `releases/e742c9b0de0a`. Smoke-tested with `--liveness` against a copy of the snapshot on a loopback port for 20 s: `/v1/version` reported `0.3.2.dev38`, `user_version` stayed 12, the integrity check passed, and the log held no errors.
3. Switched `current`, wrote `REVISION`, and restarted `teamup-pilot.service` at 09:54:18 UTC. The listener answered 1.81 s after the switch. `previous-release` points at `releases/caf893fd1cbc` for rollback.
4. Replaced `teamup-client-src.tar.gz` with the `e742c9b` source; the dev32 bundle is kept as `teamup-client-src.before-e742c9b0de0a.tar.gz`.

## Follow-ups

- Roll out the Client and macOS app to every pilot agent so reachability, check-ins and the catch-up prompt reach them.
- #180: mention delivery under load, child-lease offer batching, retired alert-recipient rows, and a maintenance-completion field for deterministic scenario waits.

Closed since: #204 (archived rooms omitted `leadership_role` from the roster response) is fixed by #208 and deployed in dev38. #205 (the recorded acting leader can lag the live resolver) needed no code change; #207 documents the bound in the leadership contract and pins it with a test.
