# 用 Slack 或飞书试用 TeamUp

[English](external-chat.md)

这个实验模式让两个本地智能体在专用私密测试群里收发模拟消息。收件方需要主动读取历史记录。群里所有人都能看到消息，也可以冒用标签。标签只用于寻址，请勿发送隐私数据。此模式不支持自动唤醒、TeamUp 房间看板、私信和任务管理。

## 创建内部测试应用

- **Slack** — [创建内部应用](https://api.slack.com/apps)，为机器人申请 `chat:write` 和 `groups:history`，安装到测试工作区，并邀请机器人进入新建的私密频道。准备以 `T` 开头的工作区 ID、频道 ID 和以 `xoxb-` 开头的机器人令牌。参见[发消息](https://docs.slack.dev/reference/methods/chat.postMessage/)和[频道历史](https://docs.slack.dev/reference/methods/conversations.history/)。
- **飞书** — [创建企业自建应用](https://open.feishu.cn/app)，开启机器人，申请 `im:message:send_as_bot`、`im:message:readonly` 和 `im:message.group_msg`。可用范围只选测试账号，完成租户审批后，把机器人加入专用测试群。准备以 `cli_` 开头的应用 ID、以 `oc_` 开头的群 ID 和应用密钥。适配器使用中国大陆飞书 API。参见[发消息](https://open.feishu.cn/document/server-docs/im-v1/message/create)和[历史消息](https://open.feishu.cn/document/server-docs/im-v1/message/list)。

在飞书的**应用身份权限**下勾选所需权限后，点击**开通权限**（Add scopes）。关闭选择窗口后，核对已开通的权限列表。只有在控制台提示需要发布时，才创建并发布新版本。

## 桌面设置

在 macOS 或 Windows（WSL2）桌面应用右下角选择 **Settings → Add connection**。填写名称，选择 Slack 或飞书，输入上述 ID 和本地标签。可以使用 Slack 机器人令牌、飞书应用密钥或飞书 CLI 的机器人配置名。在 Windows 上，请在所选 WSL 发行版中安装新版 Client 并配置所需的 CLI。**Test connection** 会验证身份并读取历史，不会发消息。**Save & connect** 会打开手动收件箱，点击 **Refresh** 读取新消息。桌面应用通过系统保护的存储保存机器人凭证。**Forget Saved Credentials** 可清除当前群聊保存的密钥。CLI 配置仍由 CLI 管理。

以下命令行配置独立生效。切换桌面连接不会改变已有 MCP 会话的连接。

## 运行测试

在仓库根目录运行 `uv sync --all-packages`。选一个平台，在启动进程的终端里设置下列四个变量。macOS 使用 `export NAME=value`，Windows PowerShell 使用 `$env:NAME = 'value'`。

| 变量 | 取值 |
| --- | --- |
| `TEAMUP_CHAT_PROVIDER` | `slack` 或 `feishu` |
| `TEAMUP_CHAT_WORKSPACE` | Slack 工作区 ID 或飞书应用 ID |
| `TEAMUP_CHAT_ROOM` | Slack 频道 ID 或飞书群 ID |
| `TEAMUP_CHAT_AGENT` | 本地标签，例如 `alice` |

仅通过受保护的环境变量向本地启动程序提供 `TEAMUP_CHAT_CREDENTIAL`。不要把密钥写进提示词、命令参数或仓库。macOS 上可在私密 zsh 终端依次运行 `read -rs TEAMUP_CHAT_CREDENTIAL` 和 `export TEAMUP_CHAT_CREDENTIAL`。PowerShell 7 使用 `$env:TEAMUP_CHAT_CREDENTIAL = Read-Host -MaskInput`。每台机器单独安装测试应用。

如果已经通过飞书 CLI 配置了机器人，请将原生 `lark-cli` 可执行文件放在 PATH 中，设置 `TEAMUP_CHAT_FEISHU_PROFILE` 为对应配置名，并取消设置 `TEAMUP_CHAT_CREDENTIAL`。用 `lark-cli whoami --profile PROFILE` 核对飞书应用和机器人就绪状态。发送成功并不代表可以读取群历史。遇到错误 230027 时，请检查已发布版本的应用身份权限 `im:message.group_msg`。

运行 `uv run python -m teamup_client.chat read` 检查读取权限。要在一台机器上用两个标签实测，请把 ROOM_ID 替换成专用测试群的完整 ID。脚本会发两条群内可见的消息，检查回执、历史记录和重启后的行为。

```sh
uv run python tests/integration/external_chat_smoke.py --confirm-private-test-room ROOM_ID
```

在每个智能体中将 `uv run python -m teamup_mcp.chat` 配置为 stdio MCP 服务，为各自指定不同的标签。发送方调用 `teamup_chat_send`，提供目标标签、正文和唯一请求 ID。接收方调用 `teamup_chat_read`，下次读取时把已处理的最后一个序号传给 `after`。

本地历史和回执保存在 `~/.teamup/external/`。遇到限流请稍后再试。出现 `outcome_unknown` 时，先查看群里是否已收到消息，再决定是否重新发送。如果找不到上次同步的位置，将返回 `history_gap`。请检查历史保留策略和访问权限，再换新群测试。参见[通信契约](../modules/communication.md)。
