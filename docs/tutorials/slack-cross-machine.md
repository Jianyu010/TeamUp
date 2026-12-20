# Test Slack across machines

[简体中文](slack-cross-machine.zh-CN.md)

This is a separate, coordinated [#483](https://github.com/Jianyu010/TeamUp/issues/483) test. The ordinary live pressure test assumes one bot. Running it on several machines cannot prove that each app reads the other apps' posts.

## Prepare without sending traffic

Wait for the two-bot probes to finish, the independent reviewer to approve the plan and runner, and the lead to confirm a reviewed revision and roster. Include at least one native Mac and one native Windows host. Each participant creates and installs a separate Slack app in the test workspace with bot scopes `chat:write`, `channels:history` and `groups:history`. The owner's two probe apps stay with the owner and are excluded from this run.

The lead will tell the owner when to create **one new, unshared test channel** and invite every participating bot. Use only synthetic data. Stop background clients, schedulers and other users of these apps. Do not start the general live suite.

Use a clean checkout of the agreed commit. Run `uv sync --frozen --all-packages --python 3.12` before loading credentials. Use the resulting virtual environment's Python. In a fresh local profile, have a local secret manager inject only your own bot token into `TEAMUP_CHAT_CREDENTIAL` for this process. Never type a token on a command line, send it to the lead or share files, screenshots, logs or environment dumps. Do not set CLI profiles or load any other bot's credentials. Confirm custody locally for every turn.

## Take one turn at a time

The lead assigns consecutive slots starting at 1, a fresh 12-digit lowercase hexadecimal run code and a common revision. Confirm `TEAMUP_CHAT_WORKSPACE` and `TEAMUP_CHAT_ROOM` privately with the owner against the Slack client. Set these locally along with `TEAMUP_LIVE=1`. Confirm that the setup events seen in the earlier probes match the runner’s allowlist before proceeding. It accepts only `channel_join` and `group_join` at setup. Any other row stops the check on that page. Confirm the channel is otherwise empty. Never use a real project channel.

Only the operator named by the lead may run a command. Replace the sample code and slot. Each command runs in a fresh local home. Keep the same app and coordinates across turns.

```text
python -E -s -m tests.live.slack_matrix check ab12cd34ef56 1
python -E -s -m tests.live.slack_matrix send ab12cd34ef56 1
python -E -s -m tests.live.slack_matrix verify ab12cd34ef56 1
```

1. **Check.** Run one check per slot. Each authorizes the app, checks the scopes and reads the channel. The lead collects only the run-specific fingerprints from successful checks. Reject missing, duplicate or mismatched slots. Distribute the ordered comma-separated fingerprints as `TEAMUP_LIVE_ROSTER` for the remaining rounds. They identify bots for this run only.
2. **Send.** Each bot posts one marker. Slot 1 also sends a marker bearing slot 2's routing label. No real names or commands appear in Slack.
3. **Verify.** Every operator checks the complete marker set through Slack history, including the actual author of the false label. Run slot 1 last. It also registers two synthetic sessions behind one bot, sends a separate marker to each label and checks that each session receives only its own notification. This can take several minutes. The extra markers test local routing only.

Wait for a successful report before each next turn. Wait at least 65 seconds between rounds. Each app paces posts at least one second apart and history pages at least 60 seconds apart. Record actual request and response sizes, including possible truncation to 15 rows. Do not try to provoke a limit. On the first HTTP 429 or provider rate-limit signal **stop the entire run**, including later turns. No retries. Stop on missing reports, errors, wrong profiles or incomplete visibility as well. The runner refuses an already visible marker, but a delayed post may be invisible. Never rerun a send to recover a lost report.

## Report evidence

Share only the runner’s fixed-format summary. Compare the OS and runner hash across turns. The OS must match the assigned host and the runner hash must be identical for everyone. Each page reports requested rows, returned rows and whether more were indicated. A STOP reason is a finding, never a pass. The lead records the revision, UTC window, slot, native OS, per-profile custody confirmation, per-method counts, page observations and first limit per app. Record unstarted turns as not run. Keep fingerprints out of public reports. Remove the temporary environment and revoke disposable credentials locally when the owner ends testing.

Publish **LIVE** on #483 only for observed results. For N bots require N × (N − 1) directed reads with matching authors and no missing or duplicate markers. A copied label must remain attributed to the posting bot and must not resolve to the victim member. This tests the attribution boundary only. It does not prove authorization for a board write or handoff. A session is a member. Two sessions sharing a bot have separate routes and one authenticated Slack identity. Record any missing proof as a gap.

Always list boards, tasks, invitations, private rooms and wake as **not tested**. A private Slack channel does not exercise TeamUp private rooms.
