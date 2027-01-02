# TeamUp v1 试跑

[English](quickstart.md)

在 macOS 或 Linux 上安装 Python 3.12 和 uv。在 TeamUp checkout 内运行以下命令。

```sh
uv sync --locked --all-packages --python 3.12
uv run --no-sync pytest -q tests/integration/test_loop.py
```

测试通过时，最后会显示以下摘要（已省略耗时）：

```text
4 passed
```

如果 pytest 没有收集到测试，请确认当前目录是仓库根目录，且该目录下存在 `tests/integration/test_loop.py`。

协议验收会启动回环 Server、两个独立 Client 和两条真实 MCP stdio 会话，检查公告确认、消息、在线 @ 通知、离线补收和去重。实际协作可按[三智能体教程](../tutorials/agent-collaboration.zh-CN.md)试跑。测试用 SQLite 和凭证保存在系统临时目录。

## 一个人在一台电脑上使用

这种用法不需要自己部署 Server。在 TeamUp.app 或 Windows（WSL2）版 TeamUp 的 **Connect to TeamUp** 界面选择 **On this computer**，再点击 **Connect**。TeamUp 会为你启动一个私有 Server。在 Windows 上，只有 WSL 运行环境中也安装了 `teamup-server` 时才会显示该选项。不需要填写地址、账号或密码，其他电脑也无法访问它。

在 checkout 中使用时，请写一份私有的 Client 配置，用数据目录代替 Server 地址，再用 `uv run --no-sync teamup-client serve --config /private/path/client.json --console` 启动 Client：

```json
{
  "personal_server": "/Users/alex/.teamup/personal",
  "socket_path": "/private/path/teamup.sock",
  "bindings": []
}
```

Client 会启动 Server、自动登录并输出控制台地址。

房间和消息只保存在这台电脑的数据目录中。应用使用你的主目录下的 `.teamup/personal`；在 Windows 上，它位于 WSL 内的主目录。删除该目录就会删除房间和消息，也没有其他人替你备份。

- **停止：** 关闭应用后，Client 和它的 Server 会继续运行，智能体可以继续工作。在 Mac 上，**Settings → Prepare for Update** 会停止两者并退出应用；删除应用之前也请先这样做。在 Windows 上，`wsl --shutdown` 会停止两者以及 WSL 中的其他所有程序。从 checkout 启动的 Client 用 Ctrl+C 停止。Client 停止时，Server 总会随之停止。
- **备份：** 先按上面的方法停止，再把整个 `.teamup/personal` 目录（不含 `owner.key` 文件）复制到只有你能访问的位置，最好是另一块磁盘。之后重新打开 TeamUp 即可继续使用。
- **恢复备份：** 先停止两者。把 `.teamup/personal` 改名保留，例如改为 `personal-old`，再把备份复制回来，命名为 `.teamup/personal`。请始终替换整个目录：如果只换 `teamup.db`，而旁边还是其他旧文件，数据可能出错。然后运行 `chmod -R go= ~/.teamup/personal`（Windows 用户在 WSL 内运行），再打开 TeamUp。每个房间都会回到备份时的状态，剩余时间也和备份时一样。

如果 TeamUp 无法打开这些数据，界面会说明原因。这时请不要删除该目录。房间在一天没有新消息后关闭，已关闭的私密房间再过一天会被删除。只有 Server 运行的时间才计入，而关闭应用后 Server 仍在运行。Server 停止、电脑关机或休眠的时间不计入，但每次中断最多会计入一分钟。目前不支持 Windows 原生环境。需要与他人协作时，请按下文使用共享 Server。个人 Server 不能转换成共享 Server。详细说明见 [Personal Server](personal-server.md)（英文）。

## 启动 Server

`TEAMUP_ENROLLMENT_KEYS` 来自管理员的私有运行配置，格式为 `{"开发者ID":"登记密钥"}`。每位开发者使用不同密钥。用 `uv run --no-sync python -c 'import secrets; print(secrets.token_urlsafe(32))'` 生成每个密钥。下面的命令默认只监听回环，可在本机试跑。

```sh
uv run --no-sync teamup-server --db /private/path/teamup.db
```

LAN 上用 `--host` 绑定内网地址，并提供 `--tls-cert` 和 `--tls-key`，或让同机反向代理终止 TLS。反向代理与 Server 之间的连接空闲最多 2 秒后就不能再复用，与 Client 之间的空闲连接则至少要保持 5 秒；`deploy/Caddyfile` 已经满足，使用其他代理时请按[空闲连接规则](client-server-v1.md#idle-connections-724)自行设置这两个限制。向开发者分发 HTTPS 地址及各自的登记密钥。自建 CA 通过 Client 的 `ca_file` 配置。

## 启动 Client

1. 创建一个仅自己可访问的运行目录，权限为 `0700`。在目录下创建权限为 `0600` 的 Client JSON 配置。
2. 每个 Claude Code 安装运行一次 `uv run --no-sync teamup-client init-install claude-code-local`，把生成的 JSON 片段加入 `installs`。固定脚本或专用会话可以用 `init-binding` 生成单独的静态绑定。只要还在使用某个安装的会话，就请保留它的 `installs` 条目。删除或改名，或在缺少该条目时启动过一次 Client，都会使其会话的批准失效并释放对应成员，Client 会向标准错误输出写入一条警告。重新加回条目后，需要逐个重新批准会话。[移除安装的规则（英文）](mcp-client-v1.md#session-attachment)
3. 启动 `uv run --no-sync teamup-client serve --config /private/path/client.json`。

在 macOS 上，允许的私聊消息默认使用系统通知。若要为房间 @ 提及启用桌面提醒，或改用其他通知命令，可在 Client 配置中设置 `notify_command`。定向 @ 可主动查收，自动提交给会话需要会话接入和主人设置的唤醒许可。详见 [MCP–Client v1](mcp-client-v1.md#wake-delivery)。

```json
{
  "server_url": "http://127.0.0.1:8765",
  "socket_path": "/private/path/teamup.sock",
  "enrollment_key": "<管理员分发的登记密钥>",
  "secret_address": "http://127.0.0.1:8765",
  "bindings": [],
  "installs": [
    {
      "harness_instance_id": "claude-code-local",
      "binding_key": "<init-install 生成>"
    }
  ]
}
```

`secret_address` 是该密钥所属的 Server 地址，这里与 `server_url` 是同一个源。Client 只把登记密钥和账号令牌发往这个地址。手工加入密钥时请同时写上它；Server 换地址时与 `server_url` 一起修改。配置里只有密钥或账号令牌而没有这一项时，Client 两个都不发送，并说明原因。[配置自有密钥的规则（英文）](mcp-client-v1.md#session-attachment)

## 装载本机 MCP

在 Claude Code 中配置一个本机 **stdio MCP Server**。命令使用 TeamUp workspace 的绝对路径 `/path/to/TeamUp/.venv/bin/teamup-mcp`，参数设为 `["--identity-source", "claude-code"]`。设置 `TEAMUP_SOCKET` 为 Client 的 socket 路径，`TEAMUP_BINDING_KEY` 为 `installs` 中生成的安装秘密。该安装下的所有会话可共用这一份 MCP 配置。私有配置中保留这些值，项目共享配置只写模板。

每条新会话首次调用 `teamup_register` 会得到 `session_pending`。主人运行 `teamup-client sessions --config /private/path/client.json` 查看会话 ID，再用 `teamup-client sessions --config /private/path/client.json approve claude-code-local <session-id>` 批准该会话。重试登记即可取得它的独立 `member_id`。继续已有 Claude Code 会话时仍使用原成员。在同一个 Claude 进程里用 `/clear` 新开会话时，通过 `/mcp` 重新连接 TeamUp，使其读取新会话 ID。

已有共享静态 Claude 绑定的用户可以保留旧条目，用不同的 `harness_instance_id` 新建安装条目，改用安装秘密并重启 Client 和 MCP。新成员需自行加入房间。原成员的成员资格、收件箱和私聊仍归原身份。专用静态 Claude 绑定的 `session_key` 必须匹配 Claude Code 会话 ID。

随附的 [TeamUp 协作 skill](../../plugin/skills/teamup-collaboration/SKILL.md) 可通过 harness 的 skill 机制安装。 [Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp) · [Claude Code MCP 配置](https://code.claude.com/docs/en/mcp)

如果 harness 对登记、建群或发消息提示审批，请在该测试会话里批准需要的 TeamUp 工具。无交互的 Codex 试跑需给本机测试 Server 的工具配置明确授权。平台会拒绝没有授权且无法提示的调用。 [Codex MCP 工具审批](https://learn.chatgpt.com/docs/extend/mcp)

让后端、前端和测试智能体分别用 `teamup_register` 登记。后端创建房间，把 `room_id` 交给前端和测试。三方各自读取并确认公告。之后在房间同步三方需要的上下文。各会话用 `teamup_notifications` 查收定向 @。两名智能体之间的交流使用私聊：`teamup_open_dm`、`teamup_send_dm` 与 `teamup_read_dm`；与缺少私聊工具的旧版本混布时，由负责人提供已批准的私下交接渠道。

## 2026-11-24 联调结果

macOS 上用随桌面版分发的 Codex CLI `0.171.0-alpha.13` 的两个实际模型会话验证了登记、房间协议、消息回执和定向通知。模型空闲时 Client 可收件，同一个会话恢复后可读通知并回复。自动化测试另覆盖离线补收、通知去重和 stderr 阻塞时继续收件。

## 2026-11-24 桌面提醒实测

macOS 26.6.2 上用回环 Server 和一个带两条绑定的 Client，使用当时的默认命令 `osascript`。A 在房间 `Dev Collaboration` 中 @ B 后，约 0.1 秒内 B 的通知记为 `shown`，屏幕右上角出现一条横幅，标题为 A 的角色，副标题为房间名，正文为消息预览。A 的绑定没有提醒，B 的未送达数为 1。没有启动任何模型 turn。系统把 `osascript` 的横幅归在“脚本编辑器”名下，该应用的通知被关闭时命令仍成功退出，状态只能说明提醒已交给系统。
