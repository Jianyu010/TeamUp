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

## Follow-ups

- Roll out the Client and macOS app so reachability, check-ins and the catch-up prompt reach the pilot agents; then start the Server with `--liveness`.
- #180: mention delivery under load, child-lease offer batching, retired alert-recipient rows, and a maintenance-completion field for deterministic scenario waits.
- Archived rooms omit `leadership_role` from the roster response.
