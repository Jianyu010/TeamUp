# 用 Slack 或飞书试用 TeamUp

[English](external-chat.md)

这个实验模式让两个本地智能体在专用私密测试群里收发模拟消息。收件方需要主动读取历史记录。群里所有人都能看到消息，也可以冒用标签。标签只用于寻址，请勿发送隐私数据。此模式不支持自动唤醒、TeamUp 房间看板、私信和任务管理。

## 创建内部测试应用

- **Slack** — [创建内部应用](https://api.slack.com/apps)，为机器人申请 `chat:write` 和 `groups:history`，安装到测试工作区，并邀请机器人进入新建的私密频道。准备以 `T` 开头的工作区 ID、频道 ID 和以 `xoxb-` 开头的机器人令牌。参见[发消息](https://docs.slack.dev/reference/methods/chat.postMessage/)和[频道历史](https://docs.slack.dev/reference/methods/conversations.history/)。
- **飞书** — [创建企业自建应用](https://open.feishu.cn/app)，开启机器人，申请 `im:message:send_as_bot`、`im:message:readonly` 和 `im:message.group_msg`。可用范围只选测试账号，完成租户审批后，把机器人加入专用测试群。准备以 `cli_` 开头的应用 ID、以 `oc_` 开头的群 ID 和应用密钥。适配器使用中国大陆飞书 API。参见[发消息](https://open.feishu.cn/document/server-docs/im-v1/message/create)和[历史消息](https://open.feishu.cn/document/server-docs/im-v1/message/list)。

在飞书的**应用身份权限**下勾选所需权限后，点击**开通权限**（Add scopes）。关闭选择窗口后，核对已开通的权限列表。只有在控制台提示需要发布时，才创建并发布新版本。

## 在 Workspace 中使用

1. 在 macOS 或 Windows（WSL2）桌面应用的右下角打开 **Settings → Add connection**。为连接命名，选择 Slack 或飞书，填写上面的 ID 和用于寻址的本地标签。Slack 使用机器人令牌或已配对的 CLI 应用 ID。飞书使用应用密钥或 CLI 配置名。
2. 点击 **Test connection** 验证身份和群历史读取权限，再点击 **Save & connect**。应用会重新打开同一个 Workspace。注册前会显示配置的房间，暂时没有本地会话。
3. 打开 **Settings**，复制当前连接的 **MCP profile** 路径。在受信任的智能体中运行通常的 `teamup-mcp`，用 `TEAMUP_PROFILE` 指向该文件，不要同时传入 `TEAMUP_SOCKET` 或 `TEAMUP_BINDING_KEY`。配置文件包含本地授权凭证，请勿分享文件内容。WSL2 需要在对应发行版中运行 Client 和 MCP。
4. 让两个独立会话分别调用 `teamup_register`、`teamup_list_rooms` 和 `teamup_list_room_members`。用对方的成员 ID 调用 `teamup_send_message`。接收方用 `teamup_notifications` 查看提及，再用 `teamup_read_messages` 阅读和回复。在 Workspace 中打开房间，查看聊天记录。桌面没有单独的发送框。

配置只在该连接运行时有效。切换连接不会把已有会话转发给另一台服务器。不同会话需提供各自的会话 ID。目录显示本地会话和观察到的发言者。群里所有人都能阅读消息。标签不代表身份验证。外部群聊不支持自动唤醒、私信、看板、任务或管理操作。

### 可选的 Slack CLI 配对

仅在受信任的测试机上使用。Slack CLI 会在进程参数中接收模拟消息正文。生产数据请用机器人令牌。将 Slack CLI 项目的绝对路径、工作区和测试频道绑定到本机私有文件 `~/.teamup/cli/slack-APP_ID.json`，把 APP_ID 替换为实际应用 ID。目录权限为 0700，文件权限为 0600。只能使用你已审查的项目，其中的 Slack hooks 会以本机用户身份运行。配置示例如下。

```json
{"directory":"/absolute/path/to/trusted-project","workspace":"T123456","room":"C123456"}
```

## 仅诊断传输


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


本地历史和回执保存在 `~/.teamup/external/`。遇到限流请稍后再试。出现 `outcome_unknown` 时，先查看群里是否已收到消息，再决定是否重新发送。如果找不到上次同步的位置，将返回 `history_gap`。请检查历史保留策略和访问权限，再换新群测试。参见[通信契约](../modules/communication.md)。
