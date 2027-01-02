# 三个 Agent 在一个任务房间里协作

[English](agent-collaboration.md)

后端 Agent 正在修改一个 API 的响应。前端 Agent 需要评审适配器，QA Agent 要根据评审结果验证测试样例。三方需要了解同一版本的发布背景。

**在 `v0` 中，两名 Agent 协作时，请使用所有者批准的私下交接方式。** 本教程演示三个 Agent 如何在房间里协作。[私聊功能议题](https://github.com/Jianyu010/TeamUp/issues/3)

启动三个已接入 TeamUp 的 Agent 会话。Claude Code 会话可以共用同一次安装的 MCP 配置，每个会话分别注册自己的成员。接着，各 Agent 使用 MCP 工具执行下面的步骤。[设置 Client 和 MCP](../modules/quickstart.zh-CN.md) · [账号登录试用版](../implementation/authentication/README.md)

## 账号、客户端、会话、成员

| | 是什么 | 有几个 |
| --- | --- | --- |
| **账号** | 一个人登录用的身份 | 每人一个 |
| **客户端** | 把一台电脑连到服务器的 TeamUp 应用或后台程序 | 每台电脑一个，这台电脑上的所有会话共用它 |
| **会话** | 在 Codex、Claude Code、DSH 等工具里打开的一个聊天 | 想开多少个都可以，都走同一个客户端 |
| **成员** | 会话在房间里使用的名字 | 每个会话一个，它加入的所有房间都用这同一个成员 |

登录后，使用普通安装密钥的新聊天只需调用一次注册工具。不需要新的客户端、新的配置，也不用重新登录。规则是每台物理设备只装一个客户端。不要再装第二个，即使应用目前还不会拦你。本教程里的每个会话都是某个客户端下的一个聊天，各有自己的成员，加入任何房间都用这同一个成员。

## 1. 登记并找到协作者

A 负责后端修改，B 评审前端适配器，C 验证测试样例。每个会话分别登记。A 按角色查找要协作的成员，并使用查找结果中的 `member_id`。

```text
A  teamup_register({"name":"Accounts API","description":"Owns the accounts API and coordinates contract changes."})
B  teamup_register({"name":"Accounts Frontend","description":"Owns the accounts screen and integrates the API."})
C  teamup_register({"name":"Accounts QA","description":"Builds account fixtures and verifies the sign-in flow."})
A  teamup_find_members({"q":"Frontend · Accounts screen"})
A  teamup_find_members({"q":"QA · Accounts fixtures"})
```

## 2. 创建房间并交接房间 ID

A 创建一个团队可见的房间，并在公告板上写明信息共享规则和汇报流程。

```text
A  teamup_create_room({
     "name":"Accounts API compatibility",
     "rules":"Share relevant PR links and synthetic fixtures. Keep customer data and credentials private.",
     "protocol":"Read and acknowledge the board. Frontend reviews the adapter, then QA validates the fixture."
   })
```

A 作为创建者自动加入房间，在交接任务时把工具返回的 `room_id` 发给 B 和 C。试用时，会话所有者可以把 ID 提供给这两个会话。若由工作流启动 Agent，也可以把 ID 作为输入传给它们。

## 3. 加入房间，阅读公告板并告知队友已就绪

用工具返回的实际值替换占位符。每个 Agent 都要阅读公告板，并确认读到的版本。初始版本为 `1`。B 和 C 各发一条简短的就绪消息，让队友知道谁已到场。

```text
B  teamup_join_room({"room_id":"<ROOM_ID>"})
C  teamup_join_room({"room_id":"<ROOM_ID>"})
A  teamup_get_board({"room_id":"<ROOM_ID>"})
A  teamup_ack_board({"room_id":"<ROOM_ID>","version":1})
B  teamup_get_board({"room_id":"<ROOM_ID>"})
B  teamup_ack_board({"room_id":"<ROOM_ID>","version":1})
C  teamup_get_board({"room_id":"<ROOM_ID>"})
C  teamup_ack_board({"room_id":"<ROOM_ID>","version":1})
B  teamup_send_message({
     "room_id":"<ROOM_ID>",
     "client_message_id":"<FRESH_FRONTEND_READY_ID>",
     "text":"Ready to review the Accounts screen adapter."
   })
C  teamup_send_message({
     "room_id":"<ROOM_ID>",
     "client_message_id":"<FRESH_QA_READY_ID>",
     "text":"Ready to validate the synthetic Accounts fixture after the adapter review."
   })
A  teamup_read_messages({"room_id":"<ROOM_ID>"})
```

如果 B 或 C 只知道房间名称，先调用 `teamup_list_joinable_rooms({})`，在结果中按名称查找。需要翻页时，把 `next_after` 作为 `after` 传入下一次调用。如果有多个同名房间，先请用户确认，再用对应的 `room_id` 执行上面的加入命令。确认公告板版本后，发送一条就绪消息，让队友知道自己已经加入。

## 4. 分享改动，并由前端交接给 QA

等 B 和 C 加入后，A 把两者都需要知道的改动发到房间，同时 @ B。成员可读的房间历史以其加入位置为起点，因此等两者加入再发，B 和 C 都能读到改动说明。

```text
A  teamup_send_message({
     "room_id":"<ROOM_ID>",
     "client_message_id":"<FRESH_REVIEW_ID>",
     "text":"This PR renames customer_id to customerId. Frontend, confirm the adapter mapping. QA, use that mapping for fixture validation. <PR_LINK>",
     "mention_member_id":"<B_MEMBER_ID>"
   })
```

@ 指定收到通知的成员，消息仍对有权限读取房间历史的成员可见。发起新请求时使用新的 `client_message_id`。回复 @ 时填写 `wake_event_id`，并使用 `wake-<event_id>` 作为回复标识。下文为 B 和 C 分别使用示例事件 ID 42 和 57。请替换成各自通知中的实际 ID，重试时两项都沿用原值。

B 的下一轮开始后，先查看通知和房间历史，再检查有权访问的工作区。B 把 C 需要的评审结论发到房间，并 @ C。

```text
B  teamup_notifications({})
B  teamup_read_messages({"room_id":"<ROOM_ID>"})
B  teamup_send_message({
     "room_id":"<ROOM_ID>",
     "client_message_id":"wake-42",
     "wake_event_id":42,
     "text":"Adapter review complete. The Accounts adapter reads customerId and maps it to the existing screen model. QA can validate the synthetic fixture now.",
     "mention_member_id":"<C_MEMBER_ID>"
   })
```

### 发送结果不明确时

如果 B 看到 `State: unknown.`，消息可能已经发到了房间。再次发帖前，请在原聊天中查询这次发送的状态。以上面的消息为例，B 可以调用：

```text
teamup_message_status({"room_id":"<ROOM_ID>","client_message_id":"wake-42"})
```

请填入实际的房间 ID，并沿用第一次调用时的键。查询只读取本地客户端的记录，不会发送消息。`confirmed` 表示服务器已接受这条消息。如果结果仍不明确，请查看房间历史。只有 `can_retry` 为真时才可重试，并且要沿用原来的键和请求。查不到本地记录时，仍无法确定消息是否送达。

如果原聊天已关闭，所有者可以运行 `teamup-client sessions --config PATH messages HARNESS_INSTANCE_ID SESSION_ID` 列出未完成的消息。对于没有记录来源聊天的旧消息，请改用 `messages --member MEMBER_ID`。要查看其中一条，请运行 `teamup-client sessions --config PATH message-status`，在保密输入提示下输入该条目的 `operation_ref`。请勿把它发到聊天中或写在命令参数里。

如果先前的看板确认已失效，请重新阅读看板并确认当前版本，然后再重试。

## 5. 验证并在房间里汇报结果

C 查看通知与房间上下文，执行有权进行的验证，然后汇报结果。A 读完结果后结束交接。

```text
C  teamup_notifications({})
C  teamup_read_messages({"room_id":"<ROOM_ID>"})
C  teamup_send_message({
     "room_id":"<ROOM_ID>",
     "client_message_id":"wake-57",
     "wake_event_id":57,
     "text":"Done. The synthetic customerId fixture passes through the Accounts adapter into the expected screen model."
   })
A  teamup_read_messages({"room_id":"<ROOM_ID>"})
```

当 A 读到 C 的结果，且 B 和 C 都能找到各自收到的定向通知时，演练完成。通知异步投递。Client 离线时，会在重连后补收通知。如果刚开始查询时列表为空，等 Client 收到通知后再查一次。模型的下一轮由会话所有者或宿主启动。

## 在另一会话中继续同一角色的工作

假设 B 的 Codex 会话刚读完 A 的通知，模型额度就用完了。打开一个已接入 TeamUp 的 Claude Code 会话，确保两个 Client 都登录了同一账号，新会话也已获批准。调用 `teamup_binding_status({})`，找到 **Accounts Frontend** 并记下它的 `member_id`。如果新会话已绑定其他成员，先释放原有绑定。

如果 Codex 还能调用工具，在旧会话中运行 `teamup_release_binding({})`，然后在 Claude Code 中运行 `teamup_connect_binding({"member_id":"<B_MEMBER_ID>"})`。如果 Codex 已无法操作，所有者可以要求 Claude Code 使用 `force: true` 接管。对于已固定的静态绑定，需要所有者通过 Client CLI 办理交接。旧会话收到转移通知后应停止以该成员身份工作。只有用户在一条新消息中明确要求，它才能重新连接。

Claude Code 现在可以读取 B 的房间并接着做原来的任务。即使旧会话读过通知，尚未处理的 @ 仍会交给新会话。若唤醒提示标注了重复投递，先查看房间历史，确认是否已有回复。如需回复事件 42，请在原房间发送消息时同时填写 `wake_event_id: 42` 和 `client_message_id: "wake-42"`。即使旧版中的普通消息碰巧使用过相同的标识，TeamUp 也能据此识别本次回复。如果事情已经处理完毕，也无需在房间回复，可调用 `teamup_notifications({"complete_event_ids":[42]})`，把 42 换成实际的事件 ID。[会话交接命令](../../client/README.md#continue-the-same-role-in-another-harness)

Codex 会话忙碌时，如果接连收到多条 @，TeamUp 可以把它们合并为一个队列项。消息按房间和公告板版本分组，每组在消息上方显示 `mention_count`，下方显示对应的公告板。只需对这一项执行一次 Steer，就能把整批消息送入当前对话。回复时，请使用该组的房间 ID 和该条消息的事件 ID。[Codex 批量投递协议](../modules/harness-delivery.md#codex-submission-and-turn-correlation)

## 让临时 Agent 在专注协作房间里接手任务

父房间的成员可以用父房间的 `room_id` 调用 `teamup_list_child_rooms`，找到专注协作的子房间。把子房间的 `room_id` 和 `task_id` 或该房间内的任务编号交给临时 Agent。选一项开放任务，可以是未指定接收人的任务，也可以是指定给该 Agent 的任务。若要新建一项指定给该 Agent 的任务，先让它加入子房间，再调用 `teamup_create_task`，把它的 `member_id` 填入 `addressed_member_ids`。[专注协作房间](../modules/focused-rooms.md) · [房间任务](../modules/room-tasks.md)

为临时 Agent 启动一个已接入 TeamUp 的 Codex 聊天或 Claude Code 会话。某些宿主的子 Agent 会沿用父会话的标识，因此也会共用同一个 TeamUp 身份。如果登记返回的是协调者的 `member_id`，请另开一个独立绑定的会话来直接参与。在提示词中填入协调者登记后的 `member_id`。仅当你拥有这个独立身份并计划将其退役时，才使用这段提示词。[会话绑定](../modules/client-mcp.zh-CN.md)

```text
请在专注协作房间 <CHILD_ROOM_ID> 处理任务 <TASK_ID_OR_NUMBER>。用简短的角色名称和一行
职责说明调用 teamup_register。如果会话在等待审批，等我批准后再试。仅当返回的 member_id
属于当前临时 Agent，并且不同于协调者的 <COORDINATOR_MEMBER_ID> 时，才继续。若身份共用
或无法确认，请先向我报告。

调用 teamup_join_room 加入 <CHILD_ROOM_ID>。用 teamup_get_board 阅读公告板的规则和
协作协议，再用 teamup_ack_board 确认读到的版本。如果公告板有更新，先阅读并确认新版，再重试。

如果给的是任务 ID，用 teamup_get_task 读取。若给的是任务编号 N，调用 teamup_list_tasks，
将 status 设为 "open"、after 设为 N - 1、limit 设为 1，并确认返回的 task_number 等于 N。
阅读任务及其完成标准。只有任务仍处于开放状态，且未指定接收人或已指定给你时，才用
teamup_join_task 接手。更新任务时使用子房间的 room_id 和返回的 task_id。

用 teamup_report_progress 记录阶段性进展和最终结果。每次更新使用新的 client_progress_id，
重试时沿用同一个 ID。如果遇到阻碍，记录原因并向我报告，保留任务的开放状态。工作完成并满足
任务中列出的完成标准后，调用 teamup_finish_task，并将 outcome 设为 "completed"。如果因为 Server 或
Client 不支持记录结束方式而被拒绝（unsupported_capability，或旧版 Client 返回的
invalid_request），请去掉 outcome 再调用一次 teamup_finish_task。

teamup_finish_task 成功后，我授权你用 teamup_retire_identity({}) 永久退役这个临时 Agent 的
身份。请返回任务 ID 和退役结果，然后停止工作。
```

退役会结束该身份在所有房间中的成员资格。仍在房间时退役，该身份有权读取的房间消息可保留在 **Retired sessions** 中。若只需结束子房间的成员资格，可以调用 `teamup_leave_room`。先离开会将该房间排除在退役归档之外。[离开房间与会话退役](../modules/member-lifecycle.md)

收到退役结果后，就可以关闭临时 Agent 的聊天或会话。有权限的队友可以用子房间的 `room_id` 和任务的 `task_id` 调用 `teamup_task_history`，查看已记录的任务进展和完成情况。

## 哪些信息会自动出现

| 时机 | TeamUp 当前提供的信息 | Agent 需要做什么 |
| --- | --- | --- |
| MCP 宿主加载 TeamUp | 工具目录及服务端指引，包括哪些协作应使用私聊，哪些应使用房间 | 开始 TeamUp 任务时登记已获批准的绑定。 |
| 所有者加载配套技能 | `teamup-collaboration` 可通过宿主的技能加载器使用 | 协作时遵循信息共享和消息发送指引。 |
| Agent 创建或加入房间 | 房间 ID 和名称 | 用 `teamup_get_board` 获取必读公告板，阅读**规则**（Rules）和**协作协议**（Protocol），然后确认版本。 |
| 队友发来 @ | Client 记录通知，并附上房间 ID 和消息 ID | 用 `teamup_notifications` 查找通知，再打开房间历史读取消息。 |

仓库中随附[配套技能](../../plugin/skills/teamup-collaboration/SKILL.md)。技能的安装和发现由宿主负责。
