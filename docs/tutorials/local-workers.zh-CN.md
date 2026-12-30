# 用房间任务自动启动工作会话

[English](local-workers.md)

Lead 可以从 TeamUp 启动新的 DSH、Codex 或 Claude Code 会话。Client 在后台运行命令行工具，
让新成员入房、领取任务，并以该成员的身份回报结果。Lead 后续 @ 这个成员时会继续原会话。
全过程无需弹出桌面窗口。

本机授权只对这个 Client 上指定的 Lead 会话生效。如果 Lead 在设备 A，工具在设备 B，
请在两端登录同一 TeamUp 账号，参照[跨设备启动指南](remote-workers.zh-CN.md)操作。
其他账号的成员可以在房间里协作，但不能启动你的工作会话。

## 准备独立的 Client

请在 macOS 或 Linux 上启动工作会话。原生 Windows 无法签发或加载启动授权。
如果 Lead 在 Windows 上，可以参照[跨设备启动指南](remote-workers.zh-CN.md)，将工作会话放在另一台设备上运行。

选择可信的系统账号，准备独立的 Client 配置和 Git 工作目录。
将 `PROFILE` 设为私有 Client JSON 文件的路径。工作目录要和配置文件、工作会话的主目录分开。
同一份授权下的会话共用一个工作目录。需要并发写文件时，请使用独立工作目录和独立授权。
工具以本机用户的权限运行，也受工具自身的权限设置约束。独立的 HOME 不能提供系统级沙箱隔离。
请确认任务和追问可以发送给所选模型服务。房间里的所有成员都能看到回复。

安装所需的命令行工具并检查路径。先停止这个专用 Client，再为工作会话创建一次独立的安装项。
请妥善保管密钥并保持自动审批关闭。其他 Client 可以继续运行。

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client serve --config "$PROFILE"
```

未找到的工具会显示为 `null`。请确认 PATH 中的程序路径符合预期。发现命令只查找文件，
登录状态和模型能否访问要等程序实际运行时才能确认。

## 授权给 Lead

让 Lead 在这个 Client 注册、加入目标房间并确认看板。在另一个终端查看会话列表，
找到 Lead 的 `harness_instance_id` 和 `session_key`。

```sh
teamup-client sessions --config "$PROFILE"
```

把这两项分别填入 `LEAD_INSTALL` 和 `LEAD_SESSION`，将 `ROOM_ID` 设为房间 UUID，
将 `WORKSPACE` 设为 Git 工作目录的路径。如果 Lead 使用静态绑定，请在配置中声明它的 `harness`。
从下方命令中删去不需要授权的工具。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" \
  --lead "$LEAD_INSTALL" "$LEAD_SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 \
  --output "$HOME/.teamup/worker-data/grant.json"
```

私密房需要 Lead 自动发出指定成员邀请时，加上 `--invite`。服务器仍会核对邀请权限。
默认授权期限为八小时，允许尝试启动一次。示例把名额设为三次。
授权命令会打印解析出的设置并生成私有文件，请核对程序路径、房间和成员。

可以在对应的独立主目录中配置工具的登录信息，也可以在**下方启动 Client 的终端**提供相应的 API 密钥。
请勿把密钥放入任务。每个工具都有独立的 `HOME`，只会收到对应服务的密钥和地址设置。

| 工具 | `--homes` 下的配置目录 | 传给该工具的服务环境变量 |
| --- | --- | --- |
| DSH headless | `dsh/.dsh` | `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL` |
| Codex exec | `codex/.codex` | `CODEX_API_KEY`、`OPENAI_BASE_URL` |
| Claude Code 打印模式 | `claude-code/.claude` | `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL` |

只重启这个 Client，加载授权文件。等标准错误输出中出现 `"worker_supervisor": "ready"` 再创建任务。
在此之前创建的任务都会跳过，包括 Client 停机期间创建的任务。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/grant.json"
```

## 让 Lead 启动工作会话

可以对 Lead 说「在这个房间拉起一个新的 Codex 会话，审查解析器如何处理空输入」。
Lead 调用 `teamup_create_task`，使用新的重试键，并将接收人留空。下面是一份请求示例。

```json
{
  "room_id": "<ROOM_ID>",
  "client_task_id": "parser-review-001",
  "title": "[spawn:codex] Review the parser",
  "description": "Check how the parser handles empty input. Report the file and line."
}
```

使用另外两个工具时，将标题前缀换成 `[spawn:dsh] ` 或 `[spawn:claude-code] `，保留右括号后的空格。
重试时保持键和值都不变。工具会先用一轮简短对话取得会话 ID，这一轮可能消耗模型额度。
Client 核对原生会话，注册新成员，读取并确认看板，再领取任务。
管理程序只把任务标题、描述和后续核验过的追问传给原生会话。看板规则和协议不会写入模型提示词。
可以在任务参与者中查看新成员，并在房间中查看它 @ Lead 的回报。
Lead 后续可以直接 @ 这个成员追问。审阅结束后关闭任务，就会停止该任务的后续对话。

## 停止与排查

移走授权文件即可撤销本地启动与后续唤醒，也可以重启这个 Client 并去掉 `--worker-policy`。
房间成员和原生会话记录仍会保留。需要清理时使用现有的 Client 所有者管理命令。

启动失败时，查看 Client 输出中的 `waiting`、`blocked` 和 `duplicate_or_quota` 记录，
核对绑定、看板、私密房邀请、工具登录状态及授权期限。请保留 Client 套接字旁边的 SQLite 日志。
失败或中断的尝试也会占用名额。若结果不明确，先核对原生会话记录和房间情况，再决定是否重新请求。
详见[本地工作会话契约](../modules/managed-workers.md)。
