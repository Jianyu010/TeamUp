# 用同一 TeamUp 账号在另一台设备上启动工作会话

[English](remote-workers.md)

假设你在设备 A 上用 Codex 做 Lead，设备 B 上装有 DSH。
请在两台设备上连接**同一个 TeamUp Server，登录同一个 TeamUp 账号**，各自绑定不同的成员。
同一台机器上的两份独立 Client 配置也可以这样使用。

设备 B 请使用 macOS 或 Linux。原生 Windows 无法签发或加载启动授权，
即使两台设备登录同一个 TeamUp 账号，也不能在原生 Windows 上启动工作会话。

在设备 B 上任选一种授权方式。你可以向现任房间 Leader 分享工具，逐个审批任务，
或预先授权指定的 Lead。预授权后，你可以直接从设备 A 派任务，无需每次在设备 B 上打开对话。

| 角色 | 职责 |
| --- | --- |
| 设备 A 上的 Lead | 指定执行目标、创建任务、审阅结果 |
| 共享的 TeamUp Server | 核实身份，保存房间成员、任务、消息和提及 |
| 设备 B 上的接收成员 | 通过本机 Client 读取任务，按你的授权处理启动请求 |
| 新工作会话 | 使用设备 B 上的 CLI 和工作目录，以新成员身份领取任务、向 Lead 回报并回答获准的追问 |

两端的 Client 都要保持正常登录。Client 会向 Server 查询当前登录账号的成员列表，核对双方的成员 ID。
显示名、房间角色、邀请和旧授权都不能证明账号归属。账号不同或无法核实时，远程启动会被阻止。
不同账号的成员仍可在房间里派任务、互相 @。

请更新两端的 Client 和 TeamUp MCP 插件。旧版 Server 如果不支持
`GET /v1/account/members`，就无法远程启动。向 Leader 分享工具还需要 Server 支持发布和查询工具清单。

跨设备请使用 HTTPS。两个独立的 Personal Server 看不到对方的房间。
两端都无需向对方开放入站端口。只需在设备 B 上准备待启动的工具和对应的模型凭据。

## 准备目标机器

在设备 B 上执行以下配置命令。将 `PROFILE` 设为已登录的专用 Client 配置文件路径，
`ROOM_ID` 设为共享房间的 UUID，`WORKSPACE` 设为可信的本地 Git 工作目录。
配置文件、主目录和凭据要放在工作目录之外。建议使用独立的系统账号。
工具以该账号的操作系统权限运行，也受工具自身的权限设置约束。独立的 HOME 不能提供系统级沙箱隔离。

工作会话仍会读取并确认当前看板。管理程序只把任务标题、描述和核验过的追问传给原生会话。
看板规则和协议不会写入模型提示词。请确认任务和追问可以发送给所选模型服务。
房间里的所有成员都能看到回复。

## 准备已有会话

如果设备 B 上的 Codex 已经在房间里，设备 A 上的 Lead 就能把申请直接发给这个成员。
你可以在原对话中做选择，无需另建接收成员。请使用支持 MCP 表单的可信交互式客户端。
先检查本机的自动化设置，有些钩子能代替用户回答表单。无人值守会话请勿开启此功能。

**首次准备。** 设备 B 需要一个关闭自动审批的 `teamup-workers` 安装项。
如果还没有，只停止设备 B 上的 Client，创建安装项后再启动。

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client serve --config "$PROFILE"
```

## 入房时或稍后向房间 Leader 授权

本例中，Server 记录的**现任房间 Leader** 是设备 A 上的 Lead。设备 B 上已有的 Codex 是普通房间成员。
无论用什么工具入房，你都可以在设备 B 上分享 DSH、Codex 或 Claude Code。

让设备 B 上的原会话先注册并绑定 TeamUp 成员，入房前后都可以准备授权。
在设备 B 上执行 `teamup-client sessions --config "$PROFILE"`，将原会话的
`harness_instance_id` 和 `session_key` 分别填入 `INSTALL` 和 `SESSION`。
只保留已经安装且愿意分享的工具。以下命令只设定本机上限，**Lead 还没有启动权限**。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --on-join \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/share.json"
```

参照[本机启动指南](local-workers.zh-CN.md#授权给-lead)配置各工具的模型凭据。
如果是私房，只有在接收成员有邀请权限且你同意自动邀请新成员时才加 `--invite`。
只重启目标 Client，加载刚才生成的文件。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/share.json"
```

你可以在设备 B 上通过三种方式打开同一个授权框。

1. **入房时选。** 原会话读取并确认看板后，你可以为指定的 Leader 选择一种或多种工具，也可以跳过。
   即使分享功能不可用，看板确认仍然有效。
2. **稍后主动选。** 让原会话带房间 ID 调用 `teamup_share_workers`，随时授权、改选或撤销。
   如果配置前已经入房，也从这里开始。改选不会重置额度。
3. **Leader 发起询问。** 设备 A 上的 Leader 从名册里找到接收成员的 ID，按下面的参数调用
   `teamup_request_worker_access`。这一步只在房间里 @ 接收成员，不指定工具，不建任务，也不启动进程。
   设备 B 上的会话收到提及后可用 `teamup_share_workers` 打开授权框。未开启唤醒时，在原会话里查看提及即可。

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "client_request_id": "ask-001"
}
```

Client 成功发布你选定的工具后，设备 A 上的 Leader 会收到私信。只有现任 Leader 能带房间 ID 调用
`teamup_list_worker_offers`。清单只显示同一账号分享的工具。先匹配接收成员的 ID，再从清单里挑工具。
例如，你分享了 DSH 和 Codex，Leader 就可以这样调用 `teamup_launch_worker`。

```json
{
  "room_id": "<ROOM_ID>",
  "offer_id": "<OFFER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

只有一种工具时可以省略 `harness`。调用成功表示任务已创建，等新成员回报后再确认启动成功。
重试前先查任务，并沿用原来的任务键。在授权范围内，Leader 无需每次重新申请。
本例允许 8 小时内尝试启动 3 次，每个工作会话最多追问 4 次。授权清单只给 Leader 看，
任务和回复在房间内公开。撤销授权后，可用清单会移除对应条目，后续追问也会停止。
此前发出的私信仍保留在历史记录里。

换 Leader 或退房重进后要重新授权。目标 Client 离线后，清单会在一分钟内失效。
不支持 MCP 表单的会话无法新增授权。要停用整个策略，将 `share.json` 移出原路径。

## 可选的逐任务确认

如果你想先看具体任务，可以在配置时选 `--ask`，与 `--on-join` 二选一。
这个模式只使用已有的房间接口，独立于 Leader 的可用工具清单。

设备 B 上的原会话需要已入房并确认看板。在设备 B 上执行
`teamup-client sessions --config "$PROFILE"`，将该会话的
`harness_instance_id` 和 `session_key` 分别填入 `INSTALL` 和 `SESSION`。
这两个值留在设备 B 上。请选定这个房间可申请的工具和使用上限，删去不需要的工具即可。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --ask \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/ask.json"
```

私密房里，只有接收申请的成员具备邀请权限时才加上 `--invite`。
按[本机工具登录说明](local-workers.zh-CN.md#授权给-lead)配置各工具的模型凭据。
用生成的文件重启这个 Client，等到输出 `"worker_supervisor": "ready"`。
此时同一账号的成员可以提出申请，启动仍需你同意。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/ask.json"
```

**发起申请。** 在设备 A 上对 Lead 说「请让设备 B 上的 Codex 启动 DSH，检查解析器」。
Lead 从名册中找到接收成员当前的 ID，替换下方占位符，调用 `teamup_request_worker`。

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

工具会创建任务并 @ 接收成员。如果投递结果不确定，重试时沿用原参数。原会话已开启唤醒时，
可以直接处理这条提及。没开启时，可以让原会话查看提及。收到请求的 Agent 用提及里的房间 ID 和
任务 ID 调用 `teamup_review_worker_request`。有些客户端会先询问是否允许调用这个 MCP 工具，
随后才显示工作会话的授权选项。

| 选项 | 效果 |
| --- | --- |
| 拒绝 | 不启动。关闭表单也不授权。 |
| 仅本次 | 只执行当前任务的首轮，不能追问。 |
| 授权期内允许 | 这个成员在本房间可继续申请同一种工具，允许在限额内追问。 |

客户端不支持表单时，申请不会获得授权。在房间里打字回复“同意”也不会生效。
拒绝或超时后需要新建申请。示例中八小时内最多尝试启动三次，允许追问时每个会话最多四次。
移走 `ask.json` 即可撤权。使用此模式可以跳过下方的预授权步骤。

## 用专用接收成员预先授权

停止目标 Client 后，创建一次工作会话安装项和接收成员绑定。
如果该配置已有独立的 `teamup-workers` 安装项且自动审批关闭，可以跳过创建安装项的步骤。

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client workers init-receiver --config "$PROFILE"
teamup-client serve --config "$PROFILE"
```

让设备 A 上的 Lead 加入房间并确认看板。在设备 B 上打开另一个终端，让接收成员入房。

```sh
teamup-client workers receive --config "$PROFILE" --room "$ROOM_ID" --name "Build Host"
```

记下返回的 `receiver_member_id`。如果私密房拒绝直接加入，提示中会包含成员 ID，
有邀请权限的房间 Leader 或 Deputy 可以向这个成员发出邀请。收到邀请后重新执行命令。
完成入房时，接收成员还没有启动权限。

## 在目标机器上授权

使用 `teamup_list_room_members` 找到设备 A 上的 Lead，将 `LEAD_MEMBER_ID` 设为该成员的 UUID。
名册用于定位成员，Client 会另行核验账号归属。
只要该 Lead 没有退房，即使你把另一个会话绑定到这个成员，原授权仍然有效。退房重进后需要重新授权。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" \
  --remote-lead "$LEAD_MEMBER_ID" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/remote.json"
```

本例允许八小时内尝试启动三次，每个工作会话最多追问四次。请从列表中删掉不需要的工具。
远程授权默认允许每个会话追问八次。设为零时只执行初始任务。

**私密房。** 接收成员具备服务器认可的邀请权限时，可以加上 `--invite` 自动邀请新工作成员。
如果想用已有的本地房间 Leader 或 Deputy 接收任务，可在授权命令中加上
`--receiver INSTALL SESSION`。这两个值从 `teamup-client sessions --config "$PROFILE"`
中获取。此时任务标题里应使用这个成员的 ID。启动授权不会授予房间管理权限。

核对生成的授权文件，按[本机工具登录说明](local-workers.zh-CN.md#授权给-lead)在独立主目录
或目标 Client 环境中配置模型凭据。用授权文件重启目标 Client，等待标准错误输出
`"worker_supervisor": "ready"`。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/remote.json"
```

## 从设备 A 派任务

Lead 调用 `teamup_create_task` 创建新任务，接收人列表留空。
请将下面两个带尖括号的占位符整体替换为实际 UUID。

```json
{
  "room_id": "<ROOM_ID>",
  "client_task_id": "parser-remote-review-001",
  "title": "[spawn:dsh@<RECEIVER_MEMBER_ID>] Review the parser",
  "description": "Check how the parser handles empty input. Report the file and line."
}
```

另外两个工具的标题前缀是 `[spawn:codex@<RECEIVER_MEMBER_ID>] ` 和
`[spawn:claude-code@<RECEIVER_MEMBER_ID>] `。右括号后保留一个空格。
每个工作会话对应一个任务。重试相同请求时沿用原来的重试键。
接收人列表留空，稍后创建的新成员才能领取任务。

在任务参与者列表和房间里核对新成员的回报。后续追问时，Lead 直接 @ **新工作成员**。
接收成员只负责接收启动请求。其他成员创建的任务、普通聊天消息和发往其他目标的任务
都不能使用这份授权。目标 Client 会跳过就绪前的任务。重启后可继续 @ 已经接单的工作成员。

## 撤销和排查

在设备 B 上，将授权文件移出配置的路径，或者停止这个专用 Client。
检测到撤权后，管理程序会取消自己正在运行的工作会话轮次。
已经写入的文件、房间成员和原生会话历史会保留。需要清理成员时使用现有的所有者命令。

先检查两端的登录状态，确认 Server 能返回当前账号的成员列表。
执行期间和收到追问时，接收端会再次核验。执行中核验失败，管理程序会中断本轮，不会自动重试。

若没有启动，请检查接收成员 ID、房间、看板确认状态、成员资格、邀请权限、名额及授权期限。
看板变化后，可再次运行 `workers receive` 让专用接收成员确认新版看板。
重启时请保留 Client 的日志数据库。详见[工作会话契约](../modules/managed-workers.md)。
