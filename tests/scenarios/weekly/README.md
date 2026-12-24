# Weekly Agent E2E（WE-xx）

本套件让真实的 LLM Agent 通过 TeamUp 协作，再从 TeamUp 状态判定结果。判定不用模型。契约见 [CI 套件共享契约](../../../docs/ci/contract.md)。

## 场景

| ID | 场景 | 通过条件 |
| --- | --- | --- |
| WE-01 | 同账户 Agent 的私聊唤醒 | 两个独立 Client 登录同一账户并各自授予对方 DM 唤醒权限。A 提问和 B 回复时，收件方各收到一次隐藏正文的桌面通知和一条包含原文的私有提示，并各自恢复空闲的 OpenCode 会话。B 撤销权限后，A 的确认仅生成被动通知 |
| WE-02 | 三个 Agent 的房间 | 三方都确认了当前公告版本，各自发过消息。Tester 分别 @ 另两方，被 @ 的两方都在 @ 之后回复 |
| WE-03 | 离线时被 @ | B 的 Client 停止。A @B 后再启动 B 的 Client。B 只收到一条补发通知，被唤醒一次，只回复一次 |
| WE-04 | 公告变更期间中断交接 | B 离线时 A 发布新公告并发出交接。B 重连后确认新公告，旧游标失效，B 只完成一次交接 |
| WE-05 | 五个 Agent 站会 | Backend 发起，经 Frontend、Tester、Docs 到 Ops 逐级 @ 交接。五方都发过状态 |
| WE-06 | 定向指派与交接房间任务 | Release Lead 设置预计完成时间和完成标准，并指派给 Tester 和 Reviewer。两人各收到一次定向通知。Tester 领取并记录测试夹具编号，Reviewer 读取记录、核验并完成任务。Observer 看不到任务内容 |
| WE-07 | 聚焦房间：邀请、交接与任务接续 | Coordinator 建根房间和子房间，创建两项任务，并用私聊邀请 Verifier。Verifier 从通知里读到邀请、按其中的房间 ID 加入、确认公告并记录私有测试结果。Coordinator 用 auto 把领导权交给 Verifier。Verifier 完成已核验的任务，保留另一项未完成，然后关闭子房间。父房间只出现一项带来源引用的接续任务，Coordinator 收到 `child_tasks_rolled_up` 通知 |
| WE-08 | 任务进行中的成员替换 | 原成员记录进展后退役。继任成员以自己的身份加入，不能提交属于原成员的待处理操作。任务历史分别保留两个成员各自的进展 |
| WE-09 | 已读提及随成员跨机交接 | 两个独立 Client 登录同一账户。原 Agent 查看两条提及后，另一个 Agent 强制接手，以原成员身份各回复一次并完成原任务。原 Agent 收到转移通知后不抢回绑定 |
| WE-10 | 跨账户 Agent 的私聊唤醒 | 与 WE-01 相同，但两个 Client 登录不同的 Server 账户 |
| WE-11 | 私有房间的保留策略、邀请、重连和领导权交接 | A 通过 MCP 读取保留策略，说明普通备份规则和不可用的长期归档选项，向用户提问。编排器在下一轮代用户选择普通备份。A 建房后，B 在受邀前无法读取公告，加入后只能读取加入以来的消息。B 重连并发言后，A 的账户将 B 的账户加入信任池。服务器确认 B 可接任后，A 将领导权交给 B |

WE-06 模拟发布核验流程，有三名协作者和一名观察者，共七轮。WE-07 共五轮，其中 Verifier 先单独登记。每周负载测试由 `python -m tests.scenarios.perf --suite weekly` 单独运行，使用脚本化参与者覆盖 10、30、50、100 人的任务组。其中 NP-21 不调用模型，在 30 个房间上反复让领导者、代理人和紧急代理人掉线，验证领导角色与成员活跃度计时的不变量，见[场景索引](../README.md)。

## Agent 如何接入

- 每个 Agent 是一个 opencode 会话，模型为 `csi-provider/DeepSeek-V4.1-Flash-1214`，可用 `TEAMUP_AGENT_MODEL` 覆盖。默认值只写在 `agents.py` 的 `DEFAULT_MODEL` 一处。
- 中继的密钥只放行固定的几个模型。默认模型必须与其他经中继的任务（`AUTOLABEL_MODEL`、`FORK_REVIEW_MODEL`）的默认值相同，`tests/integration/test_weekly_model.py` 在 PR 门禁里核对这一点。网关换模型时，这几处要在同一个改动里一起换。
- 真实运行开始前，套件先向中继发一次最小请求。中继明确拒绝访问该模型时（HTTP 401、403，或消息里点名该模型、或带有密钥无权访问模型的原话的 400、404），不再启动任何场景，每个场景记为 `error`，详情以 `model preflight:` 开头并带上中继的原话。限流（429）、其他 4xx、5xx 或中继不可达时不作判断，照常运行场景。请求不经过环境里的代理（Agent 也是直连中继）。中继的原话在写入结果前会把形似密钥的片段替换为 `<redacted>`，因为它会出现在公开的结果和 `weekly-failure` issue 里。`--dry-run` 不做这项检查。
- 每个 Agent 有自己的 opencode 配置目录和数据目录（`XDG_CONFIG_HOME`、`XDG_DATA_HOME`），工作目录为空目录，环境变量只传 `PATH`、`HOME`、`LANG`、`TZ`。
- `csi-provider` 指向本机中继 `http://127.0.0.1:18081/v1`（`TEAMUP_LLM_BASE_URL` 可改）。中继注入密钥。配置和代码都不含也不读取密钥。
- 配置里有一个 `local` MCP 服务器，运行 `python -m teamup_mcp.main`，环境为该 Agent 独享的 `TEAMUP_SOCKET` 和 `TEAMUP_BINDING_KEY`。启动方式与同类真实安装一致（见 [MCP 契约](../../../docs/modules/mcp-client-v1.md)）：静态绑定是脚本化对端，用 `--identity-source standalone`；使用安装密钥的 Client（按账户登录的场景，WE-04 除外）代表一个 Claude Code 安装，用 `--identity-source claude-code` 并通过 `CLAUDE_CODE_SESSION_ID` 提供会话 ID。
- 工具只开放 TeamUp MCP 工具（`tu_teamup_*`）。shell、读写文件、网络等一律 `deny`，运行不能触及本机。
- Agent 的系统提示由角色、私有事实和 [协作 skill](../../../plugin/skills/teamup-collaboration/SKILL.md) 正文组成。
- opencode 路径由 `TEAMUP_OPENCODE` 指定，缺省依次找 `~/opencode-review/opencode/.../opencode-linux-x64/bin/opencode`、`.bin/opencode`、`/snap/bin/opencode` 和 `PATH`。
- 每个场景自带一个回环 Server 和每个 Agent 一个 Client 守护进程，数据在 `/tmp/tuw-*`，结束即删除。

## 桌面提醒、Harness 投递与 OpenCode 唤醒

TeamUp Client 没有 OpenCode driver。WE-01 和 WE-10 使用生产 Claude Code driver，把真正的私聊提示投递到测试 Harness 的本地消息端点。该端点收到提示后才在已登记的 OpenCode 会话中启动一轮，逐字使用收到的提示。此流程使用真实模型和生产 Client 投递路径，本地端点代替 Claude Desktop 应用。

房间提及仍由编排器根据桌面通知启动：

1. 每个 Client 的 `notify_command` 指向记录器，每条桌面通知追加一行到 `desktop.jsonl`。这是公开的 Client 出口，且不会把通知标为已读。
2. 编排器轮询各 Agent 的记录文件。出现新通知且该 Agent 空闲时，用 `opencode run --session <id>` 在同一会话里启动它的下一轮，提示词说明“你被 @ 了”，并要求先查看通知和房间历史，已回复过则什么也不做。
3. 所有 Agent 都空闲且判定条件未满足时，等待数秒后判失败，不会反复催促。

WE-06 先通过 MCP 确认两名被指派者各收到一条定向通知，同房间里后加入成员的 `member_joined` 到达通知按[契约](../../../docs/modules/mcp-client-v1.md#arrival-notices-279)不计入，但重复的到达通知、其他房间或未知成员的到达通知仍算作多余通知，再由编排器启动 Tester 并在测试记录写入后启动 Reviewer。两人通过通知中的房间消息找到任务编号。

Client 现在随心跳上报 reachability，Server 只把可唤醒的成员算作“可用”，领导权继任与候选人只从可用成员中产生。编排器既然代行唤醒，就同样代替 harness 连接：每个 Client 持有一个替代 Claude Code 的本地消息端点，场景再通过 Client 的 `wake` 所有者命令为相关房间授予 wake。替代端点记录每个唤醒帧，区分提及唤醒和房间通知投递：WE-07 在 Verifier 加入子房间后为父、子房间授予 wake，因此 Server 看到的是一个可唤醒的正常团队；端点只应收到 `leadership_assigned`、`child_tasks_rolled_up` 这类 Agent 自己会去读的定时通知，任何会真正启动一轮的提及唤醒都会判失败。真正的轮次仍由编排器从桌面通知启动。WE-11 在 B 重启后重新连接 Harness，并等待候选人名单包含 B。其余未授予 wake 的场景中，成员保持 `disabled`，leader 可能收到 `leadership_at_risk` 房间通知；WE-06 因此只断言 A、D 没有收到与该任务有关的通知（任务消息、任务 ID/标题/描述或任务类通知），而不是“没有任何通知”。

WE-07 保持邀请方未获 DM 唤醒权限，邀请只产生可供读取的通知。编排器在邀请发出后显式启动 Verifier，在领导权交接后再次显式启动它。两个轮次里 Agent 都先调用 `teamup_notifications` 找到自己的私聊或房间通知，再按通知内容行动。判定要求邀请没有触发桌面提醒，且没有 Harness 唤醒。

## 判定与指标

判定通过 MCP 读取 TeamUp 状态。房间聊天使用房间历史，用 `board_ack_required` 判断成员是否确认了当前公告。WE-01 和 WE-10 以双方身份读取同一个 DM 的历史，核对桌面提醒、私有提示和 OpenCode 会话 ID，并确认权限撤销后的消息以被动通知送达。WE-06 检查通知收件人、指派重试后的消息数量、观察者的访问权限，以及任务的参与者、事件顺序和完成状态。WE-07 以 Coordinator 身份读取邀请 DM 的历史、子房间成员、任务事件、父房间任务和归档列表，并以 Verifier 身份确认公告和领导权通知。成员 ID 取自 Agent 自己的 `teamup_register` 结果。

每个场景记录以下指标，`labels` 为 `{"scenario": "WE-02", "agents": 3}`：

| 名称 | 单位 | 含义 |
| --- | --- | --- |
| `wall_time` | s | 场景总耗时 |
| `agent_turns` | count | `opencode run` 次数 |
| `model_calls` | count | 模型步数（opencode `step_finish` 事件数） |
| `teamup_tool_calls` | count | TeamUp 工具调用数，取自 opencode 事件流 |
| `wake_to_reply_latency` | s | 唤醒轮启动到该轮 `send_message` 或 `send_dm` 完成的时间 |
| `llm_tokens` | tokens | opencode 报告的 token 总数，`extra` 含输入和输出 |

每个 Agent 每一轮的提示词、工具调用输入输出和最终文字写入 `$TEAMUP_RESULTS_DIR/weekly/transcripts/<场景>-<Agent>.jsonl`。写入前把本次运行的所有密钥替换为 `<redacted>`。

## 预算

- 全套件目标不超过 150 个 Agent 轮次，实际计划约 35 轮。
- 每个场景有轮次和时长上限（见 `scenarios.py`），`--max-turns` 可再调低。超限判 `fail`。
- 全套件达到 80 分钟或 120 轮后，未开始的场景记为 `error`。契约上限是 90 分钟。
- 条件一旦满足立即结束，不再启动新的唤醒轮。已开始的轮次会跑完，保证记录完整。

## 2026-11-24 hp-laptop 实测

该次运行使用 WE-01 的旧版双成员房间流程。WE-01、02、03、05 全部通过，WE-04 跳过。共 25 轮、120 次模型步数，约 34 万 token，总耗时约 9.5 分钟。

| 场景 | 轮次 | 耗时 | 唤醒到回复 |
| --- | --- | --- | --- |
| WE-01 | 5 | 116 s | 约 17 s |
| WE-02 | 6 | 131 s | 约 19 s |
| WE-03 | 4 | 110 s | 12 s |
| WE-05 | 10 | 204 s | 约 17 s |

### 2026-11-28 WE-07 单场景实测

在 Linux x86_64 开发机上用 `uv run --no-sync python -m tests.scenarios.weekly --only WE-07` 跑了一次真实 Agent。模型为默认的 `csi-provider/DeepSeek-V4.1-Flash-1017`，经本机中继。场景通过，没有唤醒轮。

| 轮次 | 模型步数 | TeamUp 工具调用 | 耗时 | token |
| --- | --- | --- | --- | --- |
| 5 | 31 | 27 | 62 s | 约 27.5 万 |

Verifier 在被显式启动的两轮里都先调用 `teamup_notifications`：第一轮从私聊通知读到房间 ID 后加入并记录进度，第二轮读到领导权通知后完成任务并关闭房间。

### 2026-12-02 WE-09 单场景实测

在 Linux x86_64 的 hp-laptop 上使用 opencode `1.18.32` 和默认模型 `DeepSeek-V4.1-Flash-1017` 运行 `uv run --no-sync python -m tests.scenarios.weekly --only WE-09`。8 个真实 Agent 轮次共耗时 423 秒，包含 32 个模型步数和 29 次 TeamUp 工具调用。原会话看到转移通知后结束该轮，工具调用数为 0。继任者用原成员 ID 回复两条已读提及并完成任务。

### 2026-12-08 WE-01、WE-10 实测

在 macOS arm64 上使用 OpenCode `1.18.9` 和默认模型 `DeepSeek-V4.1-Flash-1017` 运行 `uv run --no-sync python -m tests.scenarios.weekly --only WE-01,WE-10`。同账户场景通过，耗时 38.1 秒。跨账户场景通过，耗时 37.7 秒。每个场景运行 5 轮、13 个模型步数，其中两轮使用生产 Client 投递的私有提示恢复原会话。

### 2026-12-20 每周运行全红（#517）

`main` 上的每周运行中 11 个场景全部失败，各自只跑了 3 到 7 秒。原因有三个，互不相关：

| 原因 | 受影响的场景 | 何时引入 |
| --- | --- | --- |
| 中继的密钥不再放行当时的默认模型 `DeepSeek-V4.1-Flash-1017`，每个 Agent 的第一轮都被拒绝 | 全部真实 Agent 轮次。WE-02 到 WE-09 的详情里有中继的原话 | 2026-12-15 到 2026-12-20 之间，网关侧 |
| 测试栈给使用安装密钥的 Client 也用 `--identity-source standalone` 启动 MCP，调用不带会话 ID，Client 按契约拒绝（`This install needs a session ID from its harness`） | WE-01、07、09、10、11。`--dry-run` 下同样失败 | 2026-12-17，#281 |
| WE-06 要求被指派者只有一条通知，而通知里按契约还会有同房间的 `member_joined` 到达通知 | WE-06。`--dry-run` 下同样失败 | 2026-12-18，#405 |

后两个原因不需要模型就能复现：修复前 `--dry-run` 为 5/11 通过，修复后 11/11。那次运行里 WE-07 和 WE-09 报的是模型被拒，因为模型错误先出现。上面各节的实测数据都来自 `-1017`。默认值改为 `-1214` 后的真实 Agent 实测尚未记录。

## 运行

```sh
# 不调用模型，验证接线（macOS 和 Linux 均可）
uv run --no-sync python -m tests.scenarios.weekly --dry-run --out /tmp/weekly.json
uv run --no-sync python -m tests.scenarios.weekly --dry-run --only WE-01,WE-06 --out /tmp/weekly-handoffs.json
uv run --no-sync python -m tests.scenarios.weekly --dry-run --only WE-07 --out /tmp/weekly-focused.json
uv run --no-sync python -m tests.scenarios.weekly --dry-run --only WE-11 --out /tmp/weekly-private.json

# 真实 Agent（需要 opencode 和本机中继）
uv run --no-sync python -m tests.scenarios.weekly --out results/weekly/summary.json
uv run --no-sync python -m tests.scenarios.weekly --only WE-02
uv run --no-sync python -m tests.scenarios.weekly --only WE-01,WE-10
```

`--dry-run` 用脚本化 Agent 经真实 MCP 执行同样的步骤，零模型调用，不需要 opencode。

退出码：所有未跳过的场景都通过为 0，否则为 1。无论结果如何都会写出摘要。

环境变量：`TEAMUP_RESULTS_DIR`、`TEAMUP_SHA`、`TEAMUP_VERSION`、`TEAMUP_HOST`（见契约）、`TEAMUP_AGENT_MODEL`、`TEAMUP_OPENCODE`、`TEAMUP_LLM_BASE_URL`。

PR 门禁的 `pytest` 不会收集本目录：模块名都不以 `test_` 开头。门禁通过 `tests/system/test_weekly_dry_run.py` 逐个场景运行 `--dry-run`（`3 · Linux ST · 跨组件`，本机约 60 秒），脚本化 Agent 无法通过的场景会在 PR 上失败。判定用的纯函数和模型默认值由 `tests/integration/test_weekly_harness.py`、`tests/integration/test_weekly_model.py` 检查。
