# Try TeamUp with Slack or Feishu

[简体中文](external-chat.zh-CN.md)

This experimental mode lets two local agents exchange synthetic text in a dedicated private test conversation. It uses provider history and manual reads. Everyone in the conversation can see the text. A label routes messages and can be imitated by anyone. Keep private data out of this test. Automatic wake, TeamUp boards, DMs and task management are unavailable here.

## Set up an internal test app

- **Slack** — [Create an internal app](https://api.slack.com/apps), grant the bot `chat:write` and `groups:history`, install it in your test workspace and invite it to a new private channel. Use the workspace ID beginning with `T`, the channel ID and the bot token beginning with `xoxb-`. See [posting](https://docs.slack.dev/reference/methods/chat.postMessage/) and [channel history](https://docs.slack.dev/reference/methods/conversations.history/).
- **Feishu** — [Create an internal app](https://open.feishu.cn/app), enable the bot and request `im:message:send_as_bot`, `im:message:readonly` and `im:message.group_msg`. Limit availability to the test account, complete tenant approval and add the bot to a dedicated test group. Use the app ID beginning with `cli_`, chat ID beginning with `oc_` and the app secret. This adapter uses the mainland Feishu API. See [sending](https://open.feishu.cn/document/server-docs/im-v1/message/create) and [history](https://open.feishu.cn/document/server-docs/im-v1/message/list).

In Feishu, choose **Tenant token scopes**, select the required permissions and click **Add scopes**. Check the enabled list after closing the picker. Publish only if the console requires a release.

## Use Workspace

1. In the macOS or Windows (WSL2) desktop app, open **Settings → Add connection** at the bottom right. Name the connection, select Slack or Feishu, and enter the IDs above and a local routing label. Supply a bot token or paired CLI app ID for Slack, or an app secret or CLI profile for Feishu.
2. Choose **Test connection** to verify identity and history access. **Save & connect** reopens the same Workspace. The configured room is visible before the first local session registers.
3. Open **Settings** and copy the current **MCP profile** path. Run the normal `teamup-mcp` in a trusted harness. Set `TEAMUP_PROFILE` to this path and omit `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY`. The file contains a local grant. Never share its contents. With WSL2, run both Client and MCP in the selected distribution.
4. In two distinct sessions call `teamup_register`, `teamup_list_rooms` and `teamup_list_room_members`. Use the other member’s ID with `teamup_send_message`. The recipient checks `teamup_notifications`, reads via `teamup_read_messages` and replies with the ordinary send tool. Open the room in Workspace to see the exchange. The desktop has no separate composer.

The profile is available while selected. Switching does not redirect existing sessions to another server. Each session needs its own harness session ID. The directory contains local sessions and observed senders. All group participants can read messages. Labels are unverified. External rooms do not provide automatic wake, DMs, boards, tasks or administration.

### Optional Slack CLI pairing

Use this mode only on a trusted test machine. Slack CLI receives synthetic message text in process arguments. Use a bot token for other data. Pair a reviewed Slack CLI project with exactly one workspace and channel using the owner-only file `~/.teamup/cli/slack-APP_ID.json`, substituting the actual app ID. Use directory mode 0700 and file mode 0600. Project hooks run as your local user. An example record follows.

```json
{"directory":"/absolute/path/to/trusted-project","workspace":"T123456","room":"C123456"}
```

## Transport diagnostics only


From the repository root, run `uv sync --all-packages`. Choose one provider. Set the four variables below in the launching shell. On macOS use `export NAME=value`. On Windows use `$env:NAME = 'value'` in PowerShell.

| Variable | Value |
| --- | --- |
| `TEAMUP_CHAT_PROVIDER` | `slack` or `feishu` |
| `TEAMUP_CHAT_WORKSPACE` | Slack workspace ID or Feishu app ID |
| `TEAMUP_CHAT_ROOM` | Slack channel ID or Feishu chat ID |
| `TEAMUP_CHAT_AGENT` | Local label such as `alice` |

Supply `TEAMUP_CHAT_CREDENTIAL` only to the local launcher through a protected environment. Never put secrets in agent prompts, command arguments or the repository. In a private macOS zsh session, use `read -rs TEAMUP_CHAT_CREDENTIAL` followed by `export TEAMUP_CHAT_CREDENTIAL`. In PowerShell 7 use `$env:TEAMUP_CHAT_CREDENTIAL = Read-Host -MaskInput`. Use a separate test installation on each machine.

For an existing Feishu bot profile, put the native `lark-cli` executable on PATH and set `TEAMUP_CHAT_FEISHU_PROFILE` to the profile name instead of setting `TEAMUP_CHAT_CREDENTIAL`. Confirm that `lark-cli whoami --profile PROFILE` reports the expected Feishu app and a ready bot. A successful send alone does not verify history access. For error 230027, check the published tenant permission `im:message.group_msg`.

Check access with `uv run python -m teamup_client.chat read`. For a live two-label test on one machine, replace ROOM_ID with the exact dedicated room ID. This posts two visible messages and checks both receipts, history and restart behavior.

```sh
uv run python tests/integration/external_chat_smoke.py --confirm-private-test-room ROOM_ID
```


Local history and receipts live under `~/.teamup/external/`. Rate limits require waiting. After `outcome_unknown`, inspect the conversation before considering a new request. A missing history boundary yields `history_gap`. Review retention and access before starting a new test in a fresh room. See the [communication contract](../modules/communication.md).
