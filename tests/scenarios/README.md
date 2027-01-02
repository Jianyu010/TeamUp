# 场景与性能基准

本目录放 PR 门禁之外的跨进程套件。目录、命令和结果格式以 [CI 套件共享契约](../../docs/ci/contract.md) 为准。所有场景不调用模型，只经公开入口访问各组件：Server 的 HTTP 与 SSE、`teamup-server` 和 `teamup-client` 命令行、Client 的 IPC socket、`teamup-mcp` 的 stdio 工具。测试不导入内部模块，也不打开 Server 数据库。

## nightly 场景

| ID | 标题 | 守护的能力 |
| --- | --- | --- |
| NS-01 | 每个包装入空 venv，控制台脚本可运行 | 三个包能从本地路径独立安装，入口命令存在并响应，运行时用的是 venv 里的包而非 checkout |
| NS-02 | 已安装的 Server 与两个 Client 启动、接线并报告健康 | quickstart 的目录与权限（0700/0600），socket 出现，`teamup-client sessions` 报告绑定已批准，Client 经 IPC 登记成功 |
| NS-02.01 | Windows Client 拒绝其他用户可读的配置目录 | 仅在 Windows 运行。授予 Everyone 读权限后，Client 应拒绝启动（#672）。其他平台由 NS-02 与 NS-11 检查权限位 |
| NS-03 | 存活检查：未认证被拒、认证后可访问、重启后身份保持 | 统一的 401 错误形状，`/v1/members/me`，SSE 就绪帧，同一数据库重启后成员、历史和幂等回执不变 |
| NS-04 | HTTP 登记幂等与按角色查找 | 重复绑定复用身份，冲突与非法输入的错误码，角色子串查找大小写不敏感 |
| NS-05 | 建房、加入与非成员拒绝 | 非成员读写返回 `not_found`，重复加入无副作用，非法 @ 目标返回 `invalid_mention` |
| NS-06 | 房间公告读取与确认门槛 | `board_read_required`、`board_ack_required`、版本冲突，确认前历史和发送被阻止，创建者同样受限 |
| NS-07 | 房间消息、@ 实时通知、离线补收与幂等重发 | 在线 Client 收到通知与桌面提醒，离线后补收且只一次，相同 `client_message_id` 返回原回执，改动内容冲突 |
| NS-08 | 两人私聊 | 双方通过 MCP 打开同一私聊、互发消息、收到通知并按顺序读取历史。第三方无法读写，也不会收到私聊通知 |
| NS-08B、NS-08C | 同账号及跨账号私聊唤醒 | 允许的发送者触发无正文的桌面提醒，正文只进入接收方的 Harness。同一条消息重试不会重复投递，未允许的发送者只产生可查询的通知 |
| NS-09 | 收件箱事件、确认、游标与 SSE 提示 | `message` 与 `mention` 事件，确认幂等且仅限本人，`after` 与 `limit`，未确认公告的房间暂缓投递，SSE `inbox_changed` |
| NS-10 | 账号登录、账号下登记 Agent、停用账号 | `teamup-server accounts` 与 `teamup-client login`（用伪终端输入口令），人类 token 与成员 token 不互通，停用后新请求 401 且打开的 SSE 在保活间隔内结束 |
| NS-11 | TLS：自签证书加 Client `ca_file` | 未安装 `openssl` 时跳过 |
| NS-12 | Client 拒绝不受信任证书的 Server | 未配置 `ca_file` 时 Client 返回 `unavailable`，不降级 |
| NS-13 | 经 Client 与 MCP 的登记和角色查找 | MCP 工具与 HTTP 语义一致 |
| NS-14 | 经 Client 与 MCP 的公告错误码 | MCP 返回的错误码与 HTTP 一致 |
| NS-15.01–13 | Client Console | 分别验证登录、房间发现、历史访问、公告编辑冲突、对话中途变更、浏览器操作、子房间与邀请、领导者离开时的交接对话框、滚动时的会话连线，房间选择与打开方式，以及会话退役的右键菜单和确认 |
| NS-15.14–15 | 桌面启动器连接正在运行的 Client | 验证以无界面模式启动的 Client 可提供已登录的 Console，原进程、Unix socket 和 MCP 会话持续可用；同一 socket 上的其他配置文件不能取得 Console 凭据 |
| NS-15.16 | 大型任务看板 | 在独立测试房间中创建 3,003 条任务，验证四个面板的总数、滚动到底部，以及加入第 1,001 条可用任务后更新对应面板 |
| NS-15.17 | 私有房间归档授权 | 在浏览器中选择创建会话并确认保留策略，用单次授权创建私有房间，再从控制台创建单独授权的私有子房间 |
| NS-15.18 | 小窗口中的会话列表 | 在三种小窗口中，会话列表始终完整显示至少一张可点击的卡片；列表下方的控件均可用键盘到达，焦点轮廓不被裁切 |
| NS-15.19 | 会话卡片上的 Remove 按钮 | Remove 与所属卡片同处一行，不增加列表长度；长名称在按钮前截断，按钮之间互不遮挡，列表两侧容得下完整的焦点轮廓 |
| NS-16.01–08 | Admin Console | 分别验证入口授权、对话记录权限、账号创建、重置、停用、浏览器操作、维护权限，以及宽屏和窄屏下带日期的时间戳是否遮挡相邻文字 |
| NS-17A–D | 房间归档 | 分别验证作者权限、停止投递、历史分页和精确的闲置截止时间 |
| NS-18 | 房间任务 | 分别验证指派可见性、MCP 任务历史与重启持久性，以及处理进度后失效的提醒 |
| NS-19A–D | 聚焦房间租约 | 在受控时钟上运行真实 Server 生命周期。分别验证提前 15 分钟的租约通知（经周期清扫到达并触发收件箱提示）、仅限接收者且可重复的确认、窗口内续租与续租后的新窗口；到期时刻的拒绝与归档、未完成任务在父房间的一次性接续及其对 restricted 内容的保护；领导权变更后通知转给新 leader；同一窗口内同一 leader 只收到一条通知（已知缺陷，`xfail(strict=True)`） |
| NS-20A–L | 已安装的 Server 和 Client 房间同步 | 验证快照与并发写入、没有 SSE 提示时的重启追赶、成员与加入版本隔离、空授权页前进、关闭房间后拒绝延迟页、移除与发送的两种顺序、同地址恢复时的代际隔离和收据重试。另验证登记响应丢失后找回同一身份，以及重连发现身份变化时暂停读取、发送、登记和退出 |
| NS-21 | 共享 Client 控制台离线启动 | 已安装的 Client 重启时让私有转发暂时不可用，验证已查看聊天和任务可读、写入被阻止，以及重连后以服务器数据刷新 |
| NS-22 | 重连后移除旧成员视图 | 成员在离线期间退出房间。重连后清除缓存的聊天，并验证再次断线时无法读取旧页面 |
| NS-23 | 同步中断时保留原授权期限 | 服务器确认账号后立即断开，验证旧页面只在原授权期限内可读，完整同步后才续期 |
| NS-24A–B | 切换账号和忘记凭据 | 验证 CLI 更换账号及在桌面尚未读取授权时执行 Forget 均会阻止打开旧缓存 |
| NS-25 | 拒绝延迟返回的任务页 | 旧权限下的读取在退出房间后才返回，不能显示或写回离线缓存 |
| NS-26A–B | 桌面重试与界面过渡 | 验证一次等待超时后继续重试、到期或拒绝后停止、缓存分页结束时保留已读内容，并在当前面板刷新后才显示 Live |
| NS-27 | 重新验证过程中撤销账号 | 账号撤销后，先前发起的授权检查即使返回成功也不能再提交写入或打开缓存 |
| NS-28 | 账号撤销后重新打开登录界面 | 已启动的 Client 仍持有 IPC 时，桌面启动器重新使用原有的等待登录端点 |
| NS-29A–F | 房间领导角色 | 在受控时钟上运行真实 Server 生命周期，成员只通过停止心跳或上报非 `ready` 的可达性变为不可用。分别验证 `GET /v1/rooms` 与 MCP `teamup_list_rooms` 的领导投影一致、真实 Client 上报的可达性决定代理人是否可用；第 6 名成员加入时自动指定的代理人不来自领导者账号、显式任命取代它并写入聊天系统行；只有代理领导者持有领导权限，不可用的代理人和不在代理的领导者收到 403，交接与任命仍只属于领导者，紧急代理人在代理人缺席满 60 秒后才设立、代理人恢复满 60 秒后才撤销，离线 12 小时的领导者不会被替换；领导者离开时由可用的代理人接任，否则按排序接任；控制台路由可读的房间日志记录领导、代理人、紧急代理人和持续 60 秒以上的代理领导变化，短暂抖动不记录，成员与无授权会话无法读取；在线但无法唤醒的领导者开始宽限期时收到 `leadership_at_risk` 通知并写入 `leader_deaf` 日志，恢复可唤醒后重新计时，离线不计时，满 30 分钟后由可用的代理人或排序第一的成员接任（`leader_unreachable`，写入聊天系统行），没有可用候选人时保持原领导者 |
| NS-29H | 已连接唤醒但未获授权的领导者（#336） | 真实 Client 与 MCP 会话创建房间并成为领导者，挂着假的 Claude Code 会话；没有所有者授权记录时，每个成员资格默认可被唤醒，`wake_readiness` 为 `ready`。所有者随后撤销授权，之后的读取不会再次授予；`teamup_connect_wake` 与 `teamup_binding_status` 返回 `wake_readiness.blocker` 为 `no_permitted_rooms`，Presence 中的上报为 `disabled`；两条 @ 都只记为 `not_allowed`，不注入会话，其中一条由 Agent 手动完成；`leadership_at_risk` 通知写明具体阻塞原因、`teamup-client wake --room` 授权操作，并说明 `teamup_connect_wake` 不能授予房间权限；所有者授权后只重放未处理的那条 @，且只重放一次；上报变为 `ready` 后宽限期解除，时钟推进超过 30 分钟领导者也不被替换 |
| NS-30A–G | 成员活跃度 | 使用 `--liveness` 默认时长和受控时钟。分别验证可达性上报进入 Presence 并按共享房间收窄、使成员变为不可唤醒，非法上报被拒且不记心跳；@ 后 10 分钟发送 `liveness_check`、再过 5 分钟标记并提醒代理领导者和发送者，重复 @ 不推迟到期时间，任何发言解除标记；check-in 与任务操作解除计时且不产生消息；连续在线 60 分钟无活动收到 idle check、再过 10 分钟标记，离线成员不收 idle check，发送私聊即解除；离线和不可唤醒成员不收 check-in 直接标记，同一接收者的提醒在 10 分钟内合并；被标记的领导者不会收到关于自己的提醒；真实 Client 断线 60 秒以上重连后只交给会话一次 catch-up 提示，短暂断线不提示 |
| NS-34A–H | 桌面房间预热和历史滚动 | 在 Chromium 中暂扣控制台响应，验证未打开的已预热房间首帧同时显示 Chats、Members 和有效 Presence，迟到响应不会覆盖当前房间，20 条历史记录与新消息并行到达时保留滚动锚点，断线后只能通过既有的离线授权打开房间。等待或重试较早历史时，加载标记和刷新延迟提示不会移动滚动位置。刷新恢复前，重新加载历史不会清除提示。无需新的预览版本即可补齐多页消息，展开的历史窗口离开 30 秒后过期 |
| NS-35、NS-35B | Codex 额度耗尽后跨机器换绑 | 同账号的两个独立 Client 经 MCP 把成员从 Codex 转交给 Claude。分别测试队列 RPC 与 CLI 回退，核对五条已读但未处理的提醒：已交给 Codex 的一条只收到“先检查”通知，从未派发的四条按序以普通提醒送达、各一次；另核对原会话防争抢通知及 60 秒冷却边界。Claude 处理完提醒后，在用户要求下重新绑定原 Codex 会话，确认它可以接收下一条提醒。
| NS-38 | 桌面端自助修改密码 | 安装 Client 和 Server，通过私有套接字验证错误密码不会结束会话，修改成功后旧密码、其他用户会话和本机离线授权失效，新密码可登录，已登记的 Agent 保留原身份。 |
| NS-39 | 隐藏房间对未列入账号不存在（HTTP 与真实 Client） | 真实 Server 上创建带 `visible_to` 的隐藏房间及其子房间。未列入账号的真实 Client 成员按已发布的路由清单逐一请求每个带房间 ID 的 HTTP 路由，并按 Client 的工具清单逐一调用每个带房间参数或只带成员、私聊、事件 ID 的 MCP 工具；对隐藏房间与对一个未使用的 ID，状态、响应头和正文必须逐字节一致，房间数据不被写入，所有列表在房间创建前后不变，未列入成员已打开的变更流在此期间没有提示，之后只提示发给它的那条私聊。列入账号的真实 Client 不需邀请即可发现并加入。被撤销的账号回到与未使用 ID 相同的回答。新增路由或工具若未加入清单，测试失败 |
| NS-40.1–14 | 隐藏房间不变量经随机历史和重启仍成立 | 固定种子的随机序列：授予、撤销、加入、离开、移除、成员退役、登记新成员、信任池变更、子房间的创建与归档、关闭后恢复和 Server 重启。每个序列都包含一次因重入限制被拒的加入、一个有自己受信账号的子房间、一次归档、一次恢复，以及一个已关闭子房间的恢复。另有四个固定序列：根房间撤销一个账号并移出另一个账号之后，把已关闭的子房间恢复为根房间、连续两次恢复到父房间之下、在根房间自身恢复之后恢复，以及在限制被解除之后恢复；三个序列在恢复前由 Agent 重新列入被撤销的账号，它在已关闭的子房间中不再受信；一个序列中，被移除后由 Agent 重新邀请的账号恢复仍信任它的子房间，得到独立的根房间，原根房间仍能移除并撤销它；一个序列中，这样的账号在限制解除之前不能创建子房间，解除之后可以；一个序列撤销受重入限制的账号，Agent 重新授予后仍不能加入，由人授予后才能加入；最后一个序列两次把房间重新打开再隐藏：只有当时在房间内或受信的账号在列表内，之前的每次强制移除（包括已由人解除的）在根房间和子房间中重新生效。每一步后与模型核对：成员当且仅当其账号在列表内时能看到房间，房间内成员的账号必在列表内，每个开放的隐藏房间（包括恢复出的房间）的受信账号必在列表内，移除后的重入限制与模型一致 |
| NS-41 | 升级前的数据库照常服务，升级后创建的隐藏房间被隐藏 | 载入由上一版本代码写出的数据库（`tests/fixtures/room_visibility`），真实 Server 升级后，旧成员得到与上一版本完全相同的房间、目录、邀请和详情回答；真实 Client 登录旧账号并读到旧历史；之后创建的隐藏房间对未列入的旧账号和无账号的旧成员不存在，授予后经重启仍可见 |
| NS-42 | 真实 Client 通过 MCP 工具创建、读取并扩大隐藏房间 | 真实 Server（带对账账本）和三个账号各自的真实 Client。领导者用 `teamup_create_room` 的 `visible_to` 创建隐藏房间（经持久化的 `create_room` 命令），读取列表；列入账号的 Client 能发现并加入；未列入账号的加入、读取列表和授予都得到 `not_found`；只有受信任的领导者能授予，重复授予不改变结果；重启后新授予的账号可加入；隐藏房间下创建的子房间同样隐藏 |
| NS-43 | 真实 Client 在没有对账账本的 Server 上拒绝隐藏房间 | Server 未带 `--reconciliation-ledger` 启动。真实 Client 的每个隐藏房间请求都以 `unsupported_capability` 和直白的说明被拒绝，Server 上不出现任何新房间（隐藏的或普通的），普通房间和私有房间照常创建 |
| NS-44 | 任何状态的隐藏房间对任何局外成员都不存在 | 进程内的真实 Server 应用和受控时钟。隐藏房间分别处于开放、手动归档、租约到期、失去受信领导者后关闭并等待清除、清除中途停止、已清除和已恢复状态，其中包括在根房间或其恢复出的房间撤销账号之后才恢复的子房间。局外成员包括从未列入账号的两个成员、无账号的旧成员，以及已撤销账号的两个成员，其中一个曾被移除并保留已归档子房间的成员关系。逐一比较每个在路径、正文或其他名称下带房间 ID 的路由、每个持久命令及其重放、事件、通知和提醒 ID、随调用者自己的房间提交的隐藏房间任务、邀请、提案和事件 ID、错误类型的令牌、未授权的运维路由和所有列表：回答与未使用的 ID 完全相同，也不多写任何数据表。已撤销账号只保留私聊中的邀请文字和自己先前命令的回执。路径中的房间 ID 和服务器 ID 的比较里，每个调用者对未使用 ID 的相同请求只发送一次，与所有隐藏房间的回答比较，结束时再发送一次确认未变。它耗时最长，因此最后运行，卡住时不会遮住其他场景 |
| NS-45 | 主人用命令行管理隐藏房间，被撤销账号的 Client 忘掉该房间 | 真实 Server（带对账账本）和两个账号各自的真实 Client。主人用 `teamup-client rooms` 创建隐藏房间、查看名单、授予和撤销账号。未列入的账号执行授予得到 `not_found`；账号仍有成员在房间内时，撤销以直白的说明被拒绝。成员离开且账号被撤销后，该账号的 Client 在一次被拒绝的读取之后检查房间，并删除本地的提及、房间名和唤醒授权等记录，只保留仅含房间 ID 的离开通知，其他房间的授权不变 |
| NS-46 | 从旧快照恢复后，隐藏房间保留之后的撤销和移除 | 带对账账本的真实 Server 进程。快照之前：有两个待处理邀请的隐藏房间、手动关闭且留有关闭通知的子房间、曾有列表和重入限制的已清除房间，以及关闭后又恢复的房间。快照之后：撤销、强制移除和 Agent 授予。先只用可见性决定、再用完整账本运行 `reconcile-restore`，并在结果上启动两次。被撤销的账号得到与未使用 ID 相同的回答，被移除的账号仍不能加入且没有待处理邀请，快照之后的授予失效，已关闭或已清除的房间不接受任何更改，已清除房间不留任何可见性记录 |
| NS-47 | 只用键盘在 Console 中管理隐藏房间 | 带对账账本的真实 Server、真实 Client 和 390 像素宽的真实浏览器页面。全程用键盘创建隐藏房间、添加账号、在用户名不存在时看到说明、先取消再确认移除账号，并确认页面没有横向滚动。他人确认看板不影响正在输入的用户名。其他账号的隐藏房间对名单内账号带标签出现，撤销后从页面消失；未列入的隐藏房间从不出现。最后在设置中隐藏一个开放房间：先保留，再确认，页面随即显示名单，其他账号立即找不到它。然后在名单下方停止隐藏：先保持隐藏，再确认，其他账号又能找到它，并且不用重新加载页面就能再次隐藏 |
| NS-48 | 已有房间转换为隐藏房间，崩溃和恢复后仍然隐藏 | 带对账账本的真实 Server 进程。一个公开房间带有私有子房间；仍有开放的公开子房间时转换被拒绝，该子房间归档并强制移除一个成员后，两个请求同时转换，只有一个成功。未列入的账号（其中一个持有待处理邀请、共享令牌和已归档子房间的成员关系）立即得到与未使用 ID 相同的回答，Server 被强制终止并重启后仍然如此，重复请求返回冲突。被移除的成员不能重新加入，直到真人解除限制，尽管同一账号的另一成员仍在房间内。另一个房间在受信账号全部更换后转换。随后把这一切之前的快照与账本对账，并在结果上启动两次：列表与转换时相同，快照之后退役的成员和之后才授予的账号都不能进入，快照中仍为开放公开状态的子房间也被隐藏，被移除的成员再次被拒绝，第二个房间保持开放并由新的受信真人恢复领导权；转换时受信、之后失去信任并被移除成员的账号在恢复后仍被拒绝 |
| NS-49A–B | 桌面窗口在两个配置之间切换，每个配置上都有 Agent 在工作 | A 为 macOS，B 为 WSL。桌面程序真实的 `main.cjs`、设置桥、启动器和 Console 页面，两个真实 Server 和各自的真实 Client 进程，只替换 Electron 和钥匙串。打不开的配置显示原因，原来的工作区继续可用；启动缓慢时显示进度，关闭设置即撤回选择，窗口不动。切换后要求登录新配置自己的账号，上一个配置迟到的回答和内容不出现，也不再收到请求。返回时仍是同一个 Client 进程，登录和房间都在，离开期间 Agent 发出的消息可见。全程不重新启动程序，关闭程序后两个 Client 继续运行 |
| NS-50 | Agent 不停工作时把连接从 SSH 改为 HTTPS 再改回 | 真实 Server、真实 OpenSSH 转发、真实 HTTPS 和真实 Client。Agent 持续发消息，另一成员持续 @ 它。经设置辅助进程改用 HTTPS，再返回 SSH，每次之后重启 Client 并输入一次密码。会话、成员、房间和授权不变，本地记录不出现新的 Server 键，同一个附着进程继续被唤醒，每条消息在房间历史中恰好出现一次，每次 @ 在通知中恰好出现一次并唤醒 Agent（Client 停止瞬间正在提交的那一次除外）。除账号令牌外，配置文件最终与开始时相同 |
| NS-51 | 一个人在一台电脑上：从首次启动到两个 Agent 对话 | 全新的主目录和真实的个人 Client，由它启动自己的个人 Server，再加两个真实 MCP 进程。全程不输入账号、地址或密码。两个 Agent 注册、进入同一房间并读到对方的消息；Server 不监听任何网络端口，密钥文件仅所有者可读。Client 停止后 Server 随之结束；重启后账号会话、成员和历史不变，无需重新注册。最后由外来服务占用 Server 的锁和 socket：Client 只发出证明的第一条消息，Agent 得到 `unavailable`，会话令牌、密钥和成员凭据均未发出。Windows 原生不支持个人 Server |
| NS-52 | 隐藏房间重新打开、再次隐藏，恢复后被移除的账号仍被挡在外面 | 带对账账本的真实 Server 进程，其中一个账号使用真实 Client 和 MCP 工具。房间隐藏时做备份；随后撤销一个账号，打开房间，移除 Client 所属的账号，再次隐藏房间。强制终止 Server，把备份与账本对账，并在结果上启动两次。备份中仍在房间内的被移除账号，以及被撤销的账号，都得到与未使用 ID 相同的回答；Client 既不能加入也看不到该房间；房间内只有第二次隐藏时列入的账号。再次打开后，被移除的账号仍需要邀请 |
| NS-54A–B | 桌面窗口切换到个人 Server，再切换离开 | A 为 macOS，B 为 WSL。桌面程序真实的 `main.cjs`、设置桥、启动器和 Console 页面，只替换 Electron 和钥匙串；一个配置使用真实的共享 Server，另一个使用个人 Server。程序先停在共享工作区，此时个人 Server 尚未启动，数据目录也不存在。切换后它的 Client 和 Server 随之启动，页面不要求登录。切换离开并终止另一个配置的 Client 后，个人 Server 仍是同一个进程，Agent 继续工作；返回时仍然登录，离开期间的消息可见。关闭程序后两者继续运行；终止个人配置的 Client 后，它的 Server 随之结束，共享 Server 不受影响。Windows 原生不支持个人 Server |
| NS-55A–G | 个人 Server 无法使用或启动缓慢时，窗口说明原因，不显示为空 | 两个 Agent 先在个人 Server 上建立房间并对话，然后停止 Client 并分别制造一种故障：A 数据库来自更新的版本；B 数据库损坏；C `server.sock` 的位置是别人的文件；D 数据目录对他人开放；E 密钥文件损坏；F 另一个程序占用锁和 socket。程序真实的 `main.cjs`、启动器和 Console 页面在 Chromium 中运行。页面显示各自的原因、数据目录的位置和“不要删除”，状态为 Server unavailable；列表不显示数量，也不显示为空。被破坏的文件保持不变。修复后，同一页面自行恢复，房间和会话重新出现。G 数据目录的锁被占用而 socket 尚未出现，与启动缓慢的 Server 相同：页面说明 Server 正在启动，状态为 Server starting…，从加载到房间出现，任何时刻都不显示为空。磁盘已满的情况无法在 CI 中真实制造，由 Server 测试覆盖。Windows 原生不支持个人 Server |
| NS-56 | 一个 worker 的完整生命周期（替身命令行） | 两个同账号的 Client。接收方共享一个工具，leader 从 offer 启动 worker；worker 加入、确认 Board、接受任务并回复。一次 @ 恢复同一会话。Client 重启后已完成的任务不会再次启动，启动预算仍计入它，剩余次数在 offer 上可见 |
| NS-57 | 不该启动时什么都不启动 | 没有策略；另一账号创建的发起者；已撤回、已过期或已用完的 offer；更换 leader；过期审批。每种情况都没有进程启动、预算不变。同一环境中的一次允许启动证明测试本可看到启动。`--ask` 模式还验证重启清除未审阅请求，以及授予过期后请求被拒 |
| NS-58 | 停止或崩溃后什么都不留下 | Client 在回合中途被停止，第二次运行中被杀死。重启后 worker 没有留下进程，中断的回合不重放，普通 @ 和任务照常工作。被 SIGKILL 的 Client 遗留 worker 进程是已知缺陷 #970，只把该条断言记为 `xfail(strict=True)`，其他步骤照常失败 |

NS-15.14–15、NS-26A 和 NS-28 涉及 macOS，仅供本地手动运行。

## Deployment scenarios

| ID | Scenario | Coverage |
| --- | --- | --- |
| NS-31A | Manual · Installed macOS Client over SSH | A checksum-verified package opens the real Console, registers through the packaged MCP CLI, keeps the same Client and member alive across window close and reopen, and reconnects through SSH after an explicit disconnect. |
| NS-31B | Manual · Desktop updates with Server stopped | A controlled TLS feed supplies Stable and Preview releases. The installed app displays NEW and dispatches Download through macOS while the TeamUp Server stays down. |
| NS-53 | Manual · Installed macOS app with its own Server | On a clean home, **On this computer** leads to a signed-in Console without an address or an account. Prepare for Update stops the Client and its Server before the app quits. The package is installed again and opens the same data directory with the same session, and two agents on the packaged MCP command talk in a room that the Console shows. A second connection of the same kind is then on screen: Prepare for Update stops the Clients of both, and both return at the next start. |
| NS-32 | Installed Linux Server update and rollback | The real Admin Console submits both candidates. A signed-in Client sees the maintenance notice before the real process stops. The success switches the active version. The failing health check restores it and preserves seeded room history. |

## 性能基准

| ID | 标题 | 指标 |
| --- | --- | --- |
| NP-01 | 两个 Agent 的 @ 通知延迟 | `dm_delivery_latency`（ms）。从 A 的 IPC 发送开始，到 B 的 Client 打印通知为止，包含 Client A、Server、SSE 和 Client B。始终用两人房间加 @，保留历史序列。实际私聊见 NP-14 |
| NP-02 | 五个 Agent 的房间聊天 | 低、中、高三档（2、10、40 条/秒）下的 `room_post_latency`、`room_fanout_latency`（ms），`room_throughput`（msg/s），`room_errors`、`room_undelivered`（count）。接收端用公开的 `/v1/events` 和 `/v1/inbox` |
| NP-03 | 历史增长 | 1k、10k、50k 条消息处的 `history_post_latency`、`history_latest_page_latency`、`history_full_scan`（ms）和 `history_db_size`（bytes，对数据库文件 `os.stat`） |
| NP-04 | 房间数量 | nightly 为 100、300 个房间，weekly 为 1,000、10,000 个房间。检查创建、目录分页和成员的房间列表 |
| NP-05–07、NP-13 | 并发发送、在线连接和 Presence | 单独改变发送并发、空闲 SSE 连接和心跳人数，再比较空闲连接与发送同时发生时的延迟 |
| NP-08 | 归档负载 | 分别验证归档与实时发送的并发行为、归档列表及历史读取 |
| NP-09 | 任务和停滞提醒 | nightly 任务组为 3、4、5 人，weekly 为 10、30、50、100 人。验证加入、进度重试、分页同步、完成竞争，以及启用和停用提醒时的对照负载 |
| NP-10 | 在线备份与恢复 | 仅 weekly。并发写入期间调用备份和校验流程，启动隔离 Server 并验证恢复数据 |
| NP-11–12 | Console 负载 | Client 刷新和历史分页，以及 Admin 轮询对聊天室延迟的影响 |
| NP-14–15 | 实际私聊延迟 | 测量持久通知可见时间，以及 Client 重连后离线消息的恢复时间 |
| NP-16 | 聚焦房间租约、续租与任务接续 | nightly 为 4 个父房间各 16 个子房间、3 轮续租，weekly 为 10 个父房间各 100 个子房间、4 轮续租，`--quick` 为 2×4、2 轮。子房间按角色分为到期、续租、手动关闭和待通知四类，并发创建。验证父房间归档与子房间创建的竞争、重复续租请求只续一次、启动清扫把未续租和多次续租的租约一并归档，以及父房间任务与未完成来源一一对应且重启后不重复。报告各类请求在并发下的延迟（ms）、重启到各到期房间可见的时间 `child_expiry_observed_lag` 和整轮清扫收敛时间 `startup_sweep_settle` |
| NP-17 | 房间同步离线恢复 | 仅 weekly。6 个 Client 离线期间通过旧接口发送 10,001 条消息，并归档另一个房间。验证旧游标失效后重建的视图与新 Client 一致，私有任务不可见，归档仍可按权限阅读。`--quick` 用 2 个 Client 和 120 条消息验证分页追赶。各 Client 依次登录同一账号，再并发读取房间。`room_sync_client_recovery`（ms）测量每个 Client 请求当前房间到历史返回的时间 |
| NP-18 | 共享 Client 离线授权与账号到期 | 仅 weekly。模拟本地授权到期、服务器会话到期和账号撤销，验证重新登录、房间追赶和旧内容被清除 |
| NP-19 | 同一个 Client 的多会话并发 @ 提醒 | nightly 验证 5 个和 10 个会话，weekly 验证 50 个会话。检查提醒路由、重试和连接状态，记录延迟和重试次数。参见[负载配置与实测记录](../../docs/ci/shared-client-load.md) |
| NP-20 | 专注协作房间的临时会话进出 | nightly 验证 8 个临时会话，weekly 验证 50 个临时会话。新会话加入时，上一批会话并发离开或退役。检查成员列表、退役后的访问和任务历史。参见[负载配置与实测记录](../../docs/ci/focused-session-churn.md) |
| NP-21 | 领导角色与成员活跃度的混沌负载 | nightly 为 6 个房间各 8 人、4 轮，weekly 为 30 个房间各 12 人、6 轮，`--quick` 为 2 个房间各 7 人、2 轮。每轮先 @ 领导者、代理人和成员以启动回复计时，再让领导者掉线、代理人随后掉线、紧急代理人也掉线，领导者和部分成员在 45 秒边界上反复抖动，全员同时掉线，然后恢复并让部分成员不可唤醒或离线直到计时到期。最后一段让一半房间的领导者在线但无法唤醒超过 30 分钟宽限期，这些房间各收敛到唯一的新领导者（原代理人）并重新指定代理人，其余房间不变。代理人和紧急代理人都真正超过 45 秒未发心跳并超过 60 秒保持期，每个房间每轮都必须设立并替换一次紧急代理人，抖动的领导者在 44 秒时可用、46 秒时不可用，这些次数不足即判失败。每一步按自身的可用性模型核对：每个房间只有一名领导者，只在无法唤醒的宽限期满后更换且纪元随之前进，代理领导者与可用性一致且只有它的 `can_edit` 为真，紧急代理人不来自领导者账号、在代理人可用时不代理并在满 60 秒的撤销保持期后消失，活跃度记录有界。最后经控制台读取房间日志，核对代理领导变化相隔至少 60 秒且成链、紧急代理人不早于 60 秒被替换、每次计时最多一次 check-in 和一次标记、同一接收者的提醒相隔至少 10 分钟。报告心跳、投影、成员列表、公告视图、发言、清扫重启、等待清扫结束和日志读取的延迟（ms），以及各类事件计数（count） |
| NP-22 | 单房间并发聊天 | 通过真实 Server 写入，同时用 Chromium 快速切换房间、向上滚动和读取历史。校验可见消息与授权历史顺序一致 |
| NP-23 | 多房间并发聊天 | 将写入分散到不同房间，校验各房间都收敛到授权历史和成员视图 |
| NP-24 | 单个共享成员的高频心跳 | 由同一个成员更新多个房间共用的 Presence，记录客户端请求数和有效徽标变化 |
| NP-25 | 多个共享成员的并发心跳 | 由不同成员并发更新 Presence，校验最终徽标，并检查有效观测期间是否出现全为 Unknown 的帧 |
| NP-26 | 混合负载和恢复 | 仅 weekly。并发写入和上报心跳，测试真实心跳过期、断开并恢复 Client 到 Server 的转发、追赶断线期间的消息，以及在成员读取尚未返回时退出房间 |
| NP-27 | 角色换机时并发收发提及 | 仅 weekly。两个独立 Client 轮流接手同一成员，分别覆盖主动释放和强制转移。并发发送期间，每条未处理的提及到达继任会话，原来的成员 ID 对应一条使用原事件 ID 的回复 |
| NP-30 | 在桌面配置之间长时间快速切换 | 仅 weekly。macOS 和 WSL 桌面程序各有三个配置，按固定种子随机执行正常切换、打不开的配置、撤回的选择、被后一次选择取代的选择、迟到的回答，以及重新启动已停止的 Client。每一轮都检查窗口只显示所选配置的内容，并让两个 Agent 继续发送消息，其 Client 进程不变。结束时没有多余的启动器或 Client 进程。报告切换到显示房间的耗时 |
| NP-31 | 双向连接变更反复中断 | 仅 weekly。30 轮（`--quick` 为 6 轮）连接变更，在证明、停止 Client、写入配置之后等步骤杀死辅助进程，或杀死 Client，或切断刚写入的连接。每轮按桌面下次启动的方式收尾，确认配置文件是完整的 SSH 或完整的 HTTPS 状态，会话和本地键不变，消息和 @ 通知不丢失也不重复。`TEAMUP_CONNECTION_CHURN_SEED` 决定中断顺序 |
| NP-32 | 房间反复隐藏和打开的随机历史 | 仅 weekly。60 个固定种子的随机历史，各 40 个随机步骤并插入一段固定顺序，包括隐藏、打开、写入账本后失败的隐藏、加入、离开、强制移除、撤销、信任变更、移交，以及开放和已关闭的子房间；部分历史以在开放房间中强制移除成员结束。每一步后复制数据库，最后用完整账本恢复每一份副本，并对结果再恢复一次。恢复不会打开房间，不会重新列入已撤销或未被最后一次隐藏列入的账号，也不会丢失强制移除。`--quick` 运行 4 个历史；`TEAMUP_HIDDEN_HISTORY_SEED` 设置第一个种子，失败时报告种子和每一步 |
| NP-33 | 个人 Server 的崩溃、同时启动和更新 | 仅 weekly。写入期间反复终止 Server 或 Client，已确认的消息不丢失、不重复，会话和账号不变。多个 Client 同时启动时只有一个 Server。新安装打开上一版 schema 的数据目录后，成员、房间和消息全部保留 |
| NP-34 | managed worker 的 offer 与启动负载 | 仅 weekly。一个临时 Server、6 个房间，每房 1 个 leader Client 和 3 个接收方 Client（`--quick` 用 2 个房间），使用真实 Client、真实 Server 与替身 worker 命令行。种子决定更换领导和停止 Client 的房间，以及每个接收方共享的工具。各房间并发验证：启动到预算用完且下一次启动被拒；租约续期（过期时间推后）；更换选择使旧 offer 失效；撤回（“Stop sharing”）后不能启动；leader 变更后旧 leader 不能列出或启动、新 leader 重新共享且预算与接收方策略共享；停止 Client 后 offer 在 60 秒内消失；在回合中停止 Client 时 worker 进程结束。记录 `worker_launch_latency`（启动请求到房间看到回复）、`worker_offer_listing_latency`（list_worker_offers 往返）、`worker_offer_publish_latency`、`worker_offer_withdraw_latency` 和 `worker_offer_aging`。`TEAMUP_WORKER_LOAD_SEED` 设置种子。约 2 分钟，内部时限 300 秒。原生 Windows 不能托管 managed worker |

每条指标的 `labels` 区分序列，例如 `{"agents": 5, "load": "low"}`、`{"history": 10000}`。`extra` 记录 CPU 数、Python 版本和平台。NP-02、NP-03 里单值指标的 `stats` 五项相同。

## 本地运行

先准备环境：

```sh
uv sync --locked --all-packages --python 3.12
```

nightly 场景。未设置 `TEAMUP_SCENARIOS` 时，普通 `pytest` 不会收集本目录：

```sh
TEAMUP_SCENARIOS=nightly uv run --no-sync pytest tests/scenarios/nightly -q
```

NS-01 会用 `uv` 建新的 venv 并从本地路径安装，沿用环境里的 `UV_DEFAULT_INDEX` 或 `UV_INDEX_URL`，并用运行 pytest 的解释器（`--python sys.executable`）。无法访问 PyPI 的机器要先设置镜像。

浏览器场景使用 Chromium。可用 `uv pip install --python .venv/bin/python playwright==1.65.2` 和 `.venv/bin/python -m playwright install --only-shell chromium` 安装。流水线设置 `TEAMUP_REQUIRE_BROWSER=1`，缺少浏览器依赖时报告失败。

性能基准。`--quick` 采用小数据集来验证脚本；正式运行 NP-02 每档持续 30 秒，NP-03 播种到 50k 条：

```sh
uv run --no-sync python -m tests.scenarios.perf --quick --out results/nightly/perf.json
uv run --no-sync python -m tests.scenarios.perf --out results/nightly/perf.json
uv run --no-sync python -m tests.scenarios.perf --only NP-01,NP-03
uv run --no-sync python -m tests.scenarios.perf --suite weekly
uv run --no-sync python -m tests.scenarios.perf --suite nightly --only NP-19
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-19
uv run --no-sync python -m tests.scenarios.perf --suite nightly --only NP-22,NP-23,NP-24,NP-25
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-22,NP-23,NP-24,NP-25,NP-26
TEAMUP_WORKER_LOAD_SEED=20261230 uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-34
```

## 结果文件

两处都按契约写 schema 1。

| 来源 | 文件 | 内容 |
| --- | --- | --- |
| `conftest.py` 的会话钩子 | `$TEAMUP_RESULTS_DIR/nightly/scenarios.json` | `scenarios` 有每个 `@pytest.mark.scenario("NS-xx", "标题")` 的状态、耗时和失败摘要，`metrics` 为空 |
| `conftest.py` 的会话钩子 | `$TEAMUP_RESULTS_DIR/progress.log` | 每个场景的开始和结束时间、NS-44 的比较进度，以及运行超过 300 秒的场景中 pytest 进程所有线程的调用栈（每 300 秒一次）。步骤因超时被终止时文件仍然保留：进度行持续出现说明只是慢，进度停止说明卡住，调用栈指出位置。子进程的调用栈不在其中 |
| `python -m tests.scenarios.perf` | `--out` 指定，默认 `$TEAMUP_RESULTS_DIR/nightly/perf.json` | `metrics` 有各基准的统计，`scenarios` 为每个 `NP-xx` 的 `pass` 或 `error` |

`TEAMUP_RESULTS_DIR` 缺省为 `results`。`TEAMUP_SHA`、`TEAMUP_VERSION`、`TEAMUP_HOST` 缺省写 `null`。预期失败的已知缺陷用 `xfail(strict=True)` 标记，结果里记为 `skip` 并在 `detail` 写明原因。xfail 意外通过会记为 `fail`。

## 共享夹具

`_stack.py` 提供临时工作区（位于 `/tmp`，避免 socket 路径过长）、Server 与 Client 守护进程启动、HTTP 客户端、MCP stdio 会话和通知记录器。失败或中断时进程会被清理，失败时把各进程日志输出到 stderr。`_results.py` 负责结果文件和统计。

`_focused_rooms.py` 为 NS-19、NS-29、NS-30、NP-16 和 NP-21 提供受控时钟的进程内 Server（`FocusedServer`）；传入 `liveness` 时按 `teamup-server --liveness` 启用回复与空闲计时。它沿用生产的生命周期，所以启动清扫和 15 秒周期的维护照常运行；`restart()` 在同一数据库上重新启动并立即触发启动清扫。回环 HTTP 客户端设置 `trust_env=False`，系统或环境里的代理不会截留本机流量。`FocusedApi.acknowledge_notices` 确认当前可见的房间通知。性能场景通过到期归档和租期提醒观察清扫进度。`_leadership.py` 为 NS-29、NS-30 和 NP-21 提供按账号登记成员、推进时钟与心跳、以重启触发清扫，以及用 `teamup-server accounts` 创建控制台账号读取房间日志的步骤。

## 2026-11-28 聚焦房间实测

在 Linux x86_64 开发机上运行，浏览器场景因缺少 Playwright 跳过。

| 检查 | 结果 | 耗时 |
| --- | --- | --- |
| NS-19A | 通过，租约通知在周期清扫后到达并带 `inbox_changed` 提示 | 16 s，其中最多 15 s 是等待下一次周期清扫 |
| NS-19B、NS-19C | 通过 | 各约 1 s |
| NS-19D | 已知缺陷，`xfail(strict=True)` | 约 1 s |
| NP-16 `--quick`（2×4，2 轮） | 通过 | 1.1 s |
| NP-16 nightly（4×16，3 轮） | 通过 | 3.6 s |
| NP-16 weekly（10×100，4 轮） | 通过 | 41 s |

NP-16 的续租轮次和到期都是时钟跳转，受测的清扫是启动清扫，所以耗时只随请求数量和并发变化。weekly 一档有 1,000 个子房间，其中 500 个在同一次启动清扫里到期，从重启到全部可见约 0.4 s。

## 2026-12-14 NS-29H 实测（#336）

在 macOS arm64 开发机上运行，Python 3.13。

| 检查 | 结果 | 耗时 |
| --- | --- | --- |
| NS-29H | 通过 | 约 32 s，启动真实 Client 与 MCP 会话 |
| NS-29H 对照（换回 `main` 的 Client、Server 与 MCP 源码） | 按预期失败：`connect_wake` 回执没有 `wake_readiness` | 约 3 s |
| NS-29G | 通过 | 约 2 s |
| NS-29A–F | 在当前 `main` 上同样失败：用登记密钥创建的房间没有领导者，属于 #301 跟踪的 nightly 红灯，与本次改动无关 | — |

NS-29H 的真实 Client 用控制台账号登录，因为只有归属人类账号的创建者才成为房间领导者；普通 `serve` 不算已登录控制台，所以没有默认唤醒授权。场景按 NS-29G 的做法在 Server 启动前创建该账号。

## 2026-11-29 领导角色与活跃度实测

在 macOS arm64 开发机上运行，Python 3.12，包含 #170 的仅代理领导者授权、紧急代理人保持期和无法唤醒领导者的换任。

| 检查 | 结果 | 耗时 |
| --- | --- | --- |
| NS-29A–E | 通过 | 合计约 35 s，NS-29A 启动真实 Client 与 MCP 会话 |
| NS-29F | 通过 | 约 26 s，模拟约 2 小时 |
| NS-30A–F | 通过 | 合计约 21 s |
| NS-30G | 通过 | 约 81 s，其中 62 s 是真实等待 Client 断线超过 60 秒 |
| NP-21 `--quick`（2 个房间 × 7 人，2 轮） | 通过 | 41 s |
| NP-21 nightly（6 × 8，4 轮） | 通过，紧急代理人设立与替换各 24 次 | 97 s |
| NP-21 weekly（30 × 12，6 轮） | 通过，4,260 次一致性检查无违例，紧急代理人设立与替换各 180 次，15 个房间因领导者无法唤醒而换任 | 621 s |

启动清扫在 Server 的维护线程上异步执行，重启返回时可能尚未完成。`_leadership.Crew.sweep` 因此在重启后经控制台路由列出 Server 上的全部房间并轮询各房间日志，所有日志连续五次（0.5 秒）都不再增长才继续。清扫的每个可观察结果都在同一事务中写入房间日志，所以日志停止增长即表示清扫已结束。NP-21 把重启耗时和等待清扫结束的耗时分别记为 `sweep_restart` 和 `sweep_settle`。

领导权限只属于代理领导者：可用的领导者，否则可用的代理人，否则紧急代理人，都不可用时名义上仍是领导者。NS-29 和 NP-21 的发布公告与 `can_edit` 检查按此规则判定。

早期版本的 `teamup-server accounts` 命令打开数据库时会把所有活跃度计时重置为 `clear`，#171 已改为只在未启用 `--liveness` 的 Server 启动时清除。NS-29、NS-30 和 NP-21 仍在启动计时之前创建控制台账号，以免依赖该修复。

### 桌面房间预热负载

NP-22 至 NP-25 使用 nightly 的 8 个房间和每轮 6 个并发操作，weekly 为 24 个房间和每轮 16 个并发操作。`--quick` 使用 2 个房间和每轮 2 个操作。NP-26 复用 weekly 配置并增加恢复步骤。需要安装 Playwright 1.65.2 和 Chromium headless shell，与 nightly 场景使用的版本一致。浏览器初始化失败时，每个受影响的基准各自报告失败。

Chromium 运行桌面界面代码，测试转发器经 Unix socket 调用真实 Client。Server 写入、授权读取、同步和 Presence 均使用真实 API。首帧、长任务、堆内存和主线程时间来自 Chromium。历史延迟按客户端是否调用 Server 的 `before` 页面分类，包含测试转发和浏览器绘制开销。聊天延迟从 Server 分配的消息时间开始，Presence 延迟从收到心跳回执开始，两者都记录到观察到相应的浏览器帧为止。同一事件只在可见时记录，报告同时包含可观察的样本数及总写入速率。Client 的 CPU 时间和 RSS 由 `ps` 提供。NP-26 扩大历史文本，记录 29 秒内再次打开时已展开的历史窗口是否保留。该现象可能由缓存淘汰或数据变化触发。

历史读取暂时不可用时，基准验证原消息和滚动锚点仍在原位，记录重试次数，并要求以原游标完成读取。健康转发期间离开 Live 状态会使该项失败。


NP-27 可用 `uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-27` 单独运行。2026-12-02 在 macOS arm64 上连续运行三次，每次有 8 个房间、每轮 32 个并发发送请求和 6 次成员交接。每次均收到 204 条提及并以同一成员身份提交 204 条不同的回复，最后以一个全新的绑定读取 Server，未处理提及为零。三次耗时 9.0–10.2 秒。
