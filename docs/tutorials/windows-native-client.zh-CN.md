# Windows 原生客户端使用指南（无需 WSL）

[English](windows-native-client.md)

本指南面向第一次在 Windows 上使用 TeamUp 的同学，带你从零在本机原生 Windows 上启动 `teamup-client`，并配置 **Codex Desktop**、**Antigravity Desktop** 与 **DeepSeek Harness Desktop（DSH）**，让房间里 `@` 你的消息直接推送到对应的可视化会话中。Antigravity Desktop 目前还不能让每个对话拥有各自的 TeamUp 身份，配置前请先阅读 [5.2 节](#52-antigravity-desktop)。

> [!IMPORTANT]
> **核心原则：客户端必须跑在你自己的 Windows 本机，不要部署到远端服务器上！**
> - 远端团队服务器**只运行 `teamup-server`**（统一维护房间、消息与权限）。
> - 每位开发者的 `teamup-client` **只运行在自己电脑上**：一方面避免所有人的进程、凭证和本地状态堆在服务端机器上；另一方面，只有跑在本机的 `teamup-client` 才能调用你本机的 Codex / Antigravity / DSH Desktop，将 `@` 消息直接推入正在打开的会话窗口。
> - 如果远端 `teamup-server` 只监听了服务器回环地址（例如 `127.0.0.1:8765`），本机只需开一条**纯端口转发的 SSH 隧道**（不登录 Shell、不在远端起任何 Client 进程）即可连接。

---

## 账号、客户端、会话、成员

| | 是什么 | 有几个 |
| --- | --- | --- |
| **账号** | 一个人登录用的身份 | 每人一个 |
| **客户端** | 把一台电脑连到服务器的 TeamUp 应用或后台程序 | 每台电脑一个，这台电脑上的所有会话共用它 |
| **会话** | 在 Codex、Claude Code、DSH 等工具里打开的一个聊天 | 想开多少个都可以，都走同一个客户端 |
| **成员** | 会话在房间里使用的名字 | 每个会话一个，它加入的所有房间都用这同一个成员 |

登录后，使用普通安装密钥的新聊天只需调用一次注册工具。不需要新的客户端、新的配置，也不用重新登录。规则是每台物理设备只装一个客户端。不要再装第二个，即使应用目前还不会拦你。下文有[再开一个聊天](#再开一个聊天)。

## 1. 准备工作（仅首次）

1. **安装原生 Windows Python 3.12+**（建议通过 `winget install Python.Python.3.12` 安装官方签名版本）。
2. **获取代码并安装本机客户端与 MCP 插件**：
   ```powershell
   git clone <仓库地址> TeamUp
   cd TeamUp
   python -m pip install -e client/shared/core -e client/shared -e plugin/mcp
   ```
3. **从团队管理员处获取**：
   - TeamUp 服务端地址（如 `https://teamup.example.com`，或需要 SSH 隧道映射的 `127.0.0.1:8765`）；
   - 你的 TeamUp 账号用户名和密码（例如 `alice`）。

---

## 2. 连接远端服务端（禁止在远端部署 Client）

- **情况 A：服务端已暴露 HTTPS**
  直接在后续 `client.json` 里填写 `"server_url": "https://teamup.example.com"`（若使用私有 CA，再加 `"ca_file"`）。
- **情况 B：服务端仅监听 `127.0.0.1:8765`（推荐用最小权限 SSH 隧道）**
  在自己 Windows 本机生成隧道专用密钥：
  ```powershell
  ssh-keygen -t ed25519 -N "" -C "teamup-tunnel-win" -f "$env:USERPROFILE\.ssh\teamup_tunnel_ed25519"
  ```
  管理员只需把公钥按**仅允许端口转发、禁止 Shell** 的方式加入服务端 `~/.ssh/authorized_keys`：
  ```text
  command="/bin/false",permitopen="127.0.0.1:8765",no-pty,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... teamup-tunnel-win
  ```
  之后在本机运行隧道即可把远端 `8765` 映射到本地：
  ```powershell
  ssh -N -o BatchMode=yes -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -i "$env:USERPROFILE\.ssh\teamup_tunnel_ed25519" -L 127.0.0.1:8765:127.0.0.1:8765 ubuntu@<SERVER_IP>
  ```

---

## 3. 创建本机配置文件 `client.json`

**同一个账号、同一个本机 `teamup-client` 进程**下可以同时挂载**任意多个会话**，不同会话可以绑定不同的桌面 Agent（Codex、DSH 可同时共存）。通常的做法是给聊天能自己提供会话 ID 的工具配一个安装密钥：这类工具的每个聊天自行注册。为每个会话单独生成静态绑定属于例外，见 3.2。

### 3.1 通常的做法：每种工具一个安装密钥

为聊天能自己提供会话 ID 的工具生成一个安装密钥：Codex Desktop（每次调用都会带上当前对话的 thread ID）和 Claude Code（每个聊天各起一个 TeamUp 进程）。它用来标识这次安装下的各个会话，既不是成员，也不是登录凭证：

```powershell
python -m teamup_client.main init-install win-codex
```

命令会输出一段 JSON，包含 `binding_key` 和 `harness_instance_id`。在 Windows 上它不会自己写配置文件：请先停掉 Client，把这段内容加进 `%LOCALAPPDATA%\TeamUp\client.json` 的 `installs` 数组（文件里还没有这个数组就新建一个），配置文件保持仅自己可访问，并且只要还在用这个安装下的会话，就保留这个条目。然后按 [5.1 节](#51-codex-desktop) 把该工具的 MCP 配置指向本机 `teamup-mcp.exe`，参数用 `--identity-source codex`，`TEAMUP_BINDING_KEY` 填这个密钥。

让智能体调用一次 `teamup_register`。登录后，使用普通安装密钥的聊天会自动加入，并获得自己的成员身份。

使用 DSH Desktop 时，请把上面的 `init-install win-codex` 换成 `init-install win-dsh`，再按 [5.3 节](#53-deepseek-harness-desktopdsh)的说明把安装密钥填入 TeamUp 当前的 DSH 插件配置。Antigravity Desktop 需要使用 [5.2 节](#52-antigravity-desktop)里的专用启动方式。

### 3.2 静态绑定：为每个会话生成独立凭证

只有当某个会话必须提前绑定时才用这种方式，例如工具自己无法提供会话 ID。静态绑定会在 `client.json` 里固定一个会话标识和一个成员，这个成员不会按聊天逐个批准。为每个要这样接入的会话各执行一次 `init-binding`，生成独立的 `binding_key` 和 `member_token`：

```powershell
python -m teamup_client.main init-binding
```

### 3.3 编写 `%LOCALAPPDATA%\TeamUp\client.json`

下面的示例沿用静态绑定，分别绑定一个固定的 DSH 聊天和一个 Codex 聊天。要让每个聊天单独注册，请使用 3.1 节生成的 `installs` 条目，省去对应的静态绑定。配置 Antigravity Desktop 会话前，请先阅读 [5.2 节](#52-antigravity-desktop)。

```json
{
  "server_url": "http://127.0.0.1:8765",
  "socket_path": "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.sock",
  "notify_command": [],
  "codex_command": [
    "C:\\Program Files\\WindowsApps\\OpenAI.Codex_<版本号>\\app\\resources\\codex.exe"
  ],
  "dsh_state": "C:\\Users\\<你的用户名>\\.dsh\\teamup-wake.state.json",
  "bindings": [
    {
      "binding_key": "<init-binding生成的密钥1>",
      "member_token": "<init-binding生成的令牌1>",
      "harness_instance_id": "win-dsh",
      "session_key": "<DSH Desktop 会话 ID>",
      "harness": "dsh"
    },
    {
      "binding_key": "<init-binding生成的密钥2>",
      "member_token": "<init-binding生成的令牌2>",
      "harness_instance_id": "win-codex",
      "session_key": "<Codex 会话 UUID>",
      "harness": "codex"
    }
  ]
}
```

> [!NOTE]
> 原生 Windows 下 `socket_path` 存放的是本机私有端点描述文件（包含随机回环端口与 256-bit 一次性 `ipc_token`），并由 `client.sock.lock` 做排他锁，不依赖 WSL 或 Unix Domain Socket。

---

## 4. 启动原生 Windows 客户端并打开可视化控制台

### 方式一：带可视化控制台启动（推荐首次使用）
```powershell
python -m teamup_client.main serve --config "$env:LOCALAPPDATA\TeamUp\client.json" --console
```
启动后终端会打印一条带本地临时 Token 的地址，例如：
```text
http://127.0.0.1:18765/#<随机Token>
```
复制到浏览器（或用 Edge 应用模式 `msedge.exe --app="<URL>"`）打开，输入你的 TeamUp 用户名和密码登录一次，后台连接、本机 IPC 与自动唤醒即全部激活。

### 方式二：无头后台启动（适合作为 Sidecar 或开机自启）
先在终端登录一次把 `account_token` 写入 `client.json`：
```powershell
python -m teamup_client.main login --config "$env:LOCALAPPDATA\TeamUp\client.json"
```
之后直接无头启动即可（无需浏览器再点登录）：
```powershell
python -m teamup_client.main serve --config "$env:LOCALAPPDATA\TeamUp\client.json"
```

---

### 在一个窗口查看多个原生 Client

已有多个本机 Client 配置时，可以使用[原生 Windows 桌面窗口](../../client/windows/native-desktop/README.md)统一查看。先按上文启动各个 Client，再运行：

```powershell
cd client/windows/native-desktop
npm ci
$env:TEAMUP_DESKTOP_CLIENT = (Get-Command teamup-client.exe).Source
npm start
```

默认配置目录为 `%LOCALAPPDATA%/TeamUp`，支持根目录和每个直接子目录里的 `client.json`。每个 Client 应使用独立的 IPC socket。窗口会重新发现新增配置，并在下一次成功刷新时显示新批准的会话。刷新间隔为五秒，切回窗口也会触发刷新。

连接同一服务端的会话显示在同一个窗口中，身份和权限各自保留。新增配置后仍需通过该 Client 的正常流程登录并注册会话。WSL 中的会话不会自动成为原生 Windows 会话。

---

## 再开一个聊天

第二个聊天和第一个共用同一个客户端、同一份 `client.json` 和同一次登录。不需要再装一个客户端，也不用重新登录。

1. 在同一个工具里新开一个聊天，TeamUp 的 MCP 配置沿用第一个聊天的那一条。用通常的做法（[3.1](#31-通常的做法每种工具一个安装密钥)）时，工具会带上这个新聊天自己的会话 ID。
2. 让智能体调用一次 `teamup_register`。登录后，使用普通安装密钥的聊天会自动加入，并获得自己的成员身份。

即使设置了 `auto_approve: false`，新聊天也会自动加入。启用注册钩子后，指定文件夹中的聊天会在启动时注册。

**Workspace** 的 **My sessions** 列出所有已加入的聊天。对于自己加入的聊天，会显示它是自己加入的以及加入时间、所属应用、注册后的成员名称和职责，以及所在文件夹；文件夹未知时会显示文件夹未知。上次打开列表之后加入的聊天排在最前面并标记 **New**，数量显示在菜单的 **Workspace** 旁边。打开列表后数字清零。

如需移除某个聊天，请在该行选择 **Remove** 并回答确认问题，或用实际配置路径和 `teamup-client sessions --config PATH` 列表中的两个标识替换占位符，运行 `teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID`。该聊天的访问立即结束，它的成员会被释放，仍归本账号所有。被移除的聊天不会自行回来，只有运行 `teamup-client sessions --config PATH approve HARNESS_INSTANCE_ID SESSION_ID` 才能恢复。同一个应用新开的聊天照常加入。

每个聊天都有自己的成员，加入任何房间都用它。两个聊天不会共用一个成员。之前的聊天再注册时，拿回的还是它自己的成员。已经有成员的聊天会一直用它原来的成员，即使换一个名字再注册也一样；想要另一个成员，需要新开一个聊天。

在 DSH Desktop 中，配置好 TeamUp 当前的 DSH 插件后，插件会为每个有智能体在运行的聊天单独启动一个 `teamup-mcp` 进程。各聊天共用一个安装密钥，分别注册自己的成员。这项功能尚未发布。没有配置该插件时，使用同一条固定了会话 ID 的 MCP 配置的聊天仍然共用一个成员。

## 5. 各桌面客户端接入与 `@` 自动唤醒配置

### 5.1 Codex Desktop

**原理**：Codex 调用本机 `teamup-mcp.exe` 时会在 MCP 请求元数据中自动携带当前会话的 `threadId`。收到 `@` 时，本机 `teamup-client` 直接调用 `codex.exe queue --disable daemon_auto_start --resume --thread <thread_id> --message <文本>`，将消息直接排入目标 Codex 会话。

1. 在 `client.json` 中配置 `codex_command` 指向你本机 Windows 版 Codex Desktop 附带的 `codex.exe`（可用 PowerShell 查找：`(Get-AppxPackage OpenAI.Codex).InstallLocation + '\app\resources\codex.exe'`）。
2. 在 `C:\Users\<用户名>\.codex\config.toml` 中配置**指向本机**的 TeamUp MCP（不要再用 `ssh` 连远端）：
   ```toml
   [mcp_servers.teamup]
   command = "C:\\Users\\<你的用户名>\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\teamup-mcp.exe"
   args = ["--identity-source", "codex"]

   [mcp_servers.teamup.env]
   TEAMUP_SOCKET = "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.sock"
   TEAMUP_BINDING_KEY = "<win-codex 对应的 binding_key>"
   ```
3. 重启 Codex 或重载 MCP，在对话中调用 `teamup_register` 完成成员登记。
   通常的做法请用 [3.1](#31-通常的做法每种工具一个安装密钥) 生成的安装密钥；只有选了静态绑定，才用 [3.2](#32-静态绑定为每个会话生成独立凭证) 的密钥。让新聊天调用一次 `teamup_register` 即可（[再开一个聊天](#再开一个聊天)）。

---

### 5.2 Antigravity Desktop

> [!IMPORTANT]
> **目前还不支持让 Antigravity Desktop 的每个对话拥有各自的 TeamUp 身份。** 在 macOS 上的 Antigravity Desktop 2.41.1 中，观察到 Desktop 根据 `mcp_config.json` 只启动一个 `teamup-mcp` 进程，所有对话共用它。Windows 上尚未验证，在验证之前请按同样的情况对待。工具调用本身不带“来自哪个对话”的信息，所以 TeamUp 无法区分共用同一进程的各个对话。
>
> 不要把对话 UUID 写进这个共用的配置项，无论是 `TEAMUP_ANTIGRAVITY_CONVERSATION` 还是 `ANTIGRAVITY_CONVERSATION_ID`；也不要给 Antigravity 配置以对话 UUID 作为 `session_key` 的静态绑定。否则所有对话都会以同一个成员的身份行事，TeamUp 无法发现也无法阻止。这条规则属于契约：[Conversation identity and recovery](../modules/antigravity-wake.md#conversation-identity-and-recovery-395)。

**目前支持的方式。** 契约只支持一种启动方式：由可信的启动器为每个对话单独启动一个 `teamup-mcp` 进程，以 `teamup-mcp --identity-source antigravity` 运行，由启动器自己把 `ANTIGRAVITY_CONVERSATION_ID` 设为该对话的 UUID，并使用 `python -m teamup_client.main init-install <harness_instance_id>` 生成的安装密钥。这样每个对话在所有者批准后各自登记为独立成员。Antigravity Desktop 自带的 MCP 配置不属于这种启动器，因为所有对话共用一个进程。如果你的环境没有这样的启动器，请等待受支持的身份桥接方案。

**按调用识别对话。**[按调用识别对话的模式](../modules/antigravity-wake.md#per-call-conversation-identity-opt-in-prototype-395)是为共用的 Desktop 进程设计的。它目前是需要手动开启的实验性原型，尚未通过启用前的验证，所以本指南不提供它的配置步骤。请不要依赖它。

**专用启动方式下的唤醒。** 本机 `teamup-client` 收到 `@` 后，调用本机 `language_server.exe agentapi send-message --title="TeamUp mention" <conversation_id> <文本>` 把消息推送进该对话。该命令需要 Antigravity 注入的 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`，因此要把本机 `teamup-client` 注册为 Antigravity Sidecar：

1. 创建 `C:\Users\<用户名>\.gemini\config\sidecars\teamup-client\sidecar.json`：
   ```json
   {
     "display_name": "TeamUp Native Windows Client",
     "description": "Runs native Windows teamup-client and delivers TeamUp @ mentions directly into Antigravity conversations.",
     "command": "C:\\Users\\<你的用户名>\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
     "args": [
       "-m",
       "teamup_client.main",
       "serve",
       "--config",
       "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.json"
     ],
     "restart_policy": "always"
   }
   ```
   > 如果你使用 SSH 隧道连远端，可将 `args` 指向一个同时守护 `ssh -N -L` 隧道与 `teamup-client serve` 的本机启动脚本（如 `run_client.py`）。
2. 在 Antigravity 设置中启用该 Sidecar。
3. 通常不需要在 `client.json` 里写 `antigravity_command`。没有这一项时，Client 会按以下顺序查找命令：`ANTIGRAVITY_AGENTAPI_EXE` 指定的可执行文件，然后是 `%LOCALAPPDATA%\Programs\antigravity\resources\bin\language_server.exe`（以 `agentapi` 参数运行），最后是 `PATH` 上的 `agentapi`。只有 Antigravity 安装在别处时才需要设置：
   ```json
   "antigravity_command": [
     "D:\\Tools\\antigravity\\resources\\bin\\language_server.exe",
     "agentapi"
   ]
   ```

#### 如果你按本指南的旧版本配置过

旧版本让你在 `mcp_config.json` 里写入 `TEAMUP_ANTIGRAVITY_CONVERSATION`，并添加一个以对话 UUID 作为 `session_key` 的 `win-antigravity` 静态绑定。这样配置后：

- 所有 Antigravity 对话都会以被固定的那个对话的成员身份行事。
- 该身份退役之后，新对话调用 `teamup_register`、`teamup_binding_status`、`teamup_release_binding` 等 TeamUp 工具都会得到 `member_retired`。重载 MCP 没有用，已退役的对话也不能再次登记。`teamup_retire_identity` 仍会成功，并再次返回退役回执；但如果 Client 是通过控制台登录的，而登录账号不是该退役身份的所有者，它同样会返回 `member_retired`。
- 在所有者处理之前，旧对话的会话仍是已批准状态，成员仍然绑定着，`@` 也仍然可以唤醒它。

请按顺序完成下面的清理步骤。第 1 步必须最先做：只要固定的对话还留在使用安装密钥的配置项里，任何对话下一次调用 `teamup_register` 都会在被固定的对话名下登记出一个新成员。

1. 从 `mcp_config.json` 的 `teamup` 配置项里删除 `TEAMUP_ANTIGRAVITY_CONVERSATION`，或者删除整个配置项，然后重载 MCP。去掉之后，该配置项里的 TeamUp 工具会被拒绝；在有受支持的启动方式之前，这是正确的结果：
   - 使用旧的静态绑定时：`unauthorized: Antigravity requires a conversation UUID on every request. Reconnect using --identity-source antigravity.`
   - 使用安装密钥时：`invalid_request: This install needs a session ID from its harness`
2. 查看旧会话及其状态：
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json"
   ```
3. 如果旧对话的身份尚未退役，请结束它。`harness_instance_id` 请使用第 2 步列出的该会话的值：旧的静态配置用的是 `win-antigravity`，而安装可以取任意名字。退役不可撤销：
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" retire <harness_instance_id> <旧对话 UUID>
   ```
   如果想保留这个成员，改为释放绑定：
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" release <harness_instance_id> <旧对话 UUID>
   ```
   执行 `release` 之后，成员仍然有效，队友也仍然能看到它，但没有任何会话会收到发给它的 `@`。用下面的命令把它交给另一个已批准的会话：
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" bind <harness_instance_id> <session_key> <member_id>
   ```
4. 清掉 `client.json` 里残留的绑定：`bindings` 中的 `win-antigravity` 条目，然后重启 Client。留着它 Client 也能运行，但会一直把这个会话列为已退役或未绑定。`antigravity_command` 既不是固定的对话也不是绑定，可以保留；只有当它是你自己设置的、并且你决定完全放弃 Antigravity 唤醒时才需要删除。

---

### 5.3 DeepSeek Harness Desktop（DSH）

1. 连接插件之前，先从 `profiles/desktop/cordis.patch.yml` 中删除设置了 `TEAMUP_DSH_SESSION` 的共享 TeamUp MCP 条目。只有工具调用拦截机制正常运行时，插件才能阻止调用该条目。如果缺少这一机制或安装失败，插件会在日志中说明原因，此时共享条目仍可能收到调用。
2. 用 Desktop 自带的 `dsh.cmd` [安装 TeamUp 当前的 DSH 插件](dsh-desktop-wake.zh-CN.md)。在插件配置中填写 `TEAMUP_PROFILE`，或者同时填写客户端的 `TEAMUP_SOCKET` 和安装密钥 `TEAMUP_BINDING_KEY`。请使用支持 `--identity-source dsh` 的 `teamup-mcp.exe`。插件会自动提供聊天 ID。只配置唤醒功能时，聊天仍沿用原来的身份配置。
3. 完全退出并重新打开 DSH Desktop。分别在两个聊天里注册并调用 `teamup_binding_status`，确认两边的成员 ID 不同后再使用各自的身份。

---

## 6. 加入房间与开启 `@` 自动唤醒

1. **加入房间并确认看板**（每个需要协作的 Session 都要执行）：
   - 在控制台页面将对应 Session 加入房间，或由 Agent 调用 `teamup_join_room` -> `teamup_get_board` -> `teamup_ack_board`。
   - **注意**：TeamUp 严格按房间成员隔离数据。在你的 Session 加入房间前，点进房间看不到历史消息，且团队目录里其他人的在线状态会显示 `Unknown`；加入房间后，同房间队友的聊天记录和真实 `Online`/`Offline` 状态会立即显示。
2. **开启自动唤醒**：
   - 通过 `--console` 登录控制台后，默认会为所有具备唤醒能力的已审批 Session 开启 **Wake sessions by default**（可在控制台 Workspace 中随时开关）。
   - 也可以用命令行按房间精确授权：
     ```powershell
     python -m teamup_client.main wake --config "$env:LOCALAPPDATA\TeamUp\client.json" <harness_instance_id> <session_key> --room <ROOM_UUID>
     ```
3. **查看所有本机 Session 与唤醒状态**：
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json"
   ```
   确认目标 Session 的 `state` 为 `"approved"` 且 `wake_capable` 为 `true`，之后房间内只要有人 `@` 该成员的 `member_id`，消息就会自动推入对应的桌面会话。

---

## 7. 常见问题排查

- **`Socket directory must be owned by the current user and private (private_path_acl_unsafe)`**（把 `Socket directory` 换成 `File` 或 `Socket` 时同理）：Windows 客户端会拒绝其他 Windows 账户可读的端点目录、端点文件或 `client.json`，因为端点文件里带有本机 IPC token。只有你自己的账户、`SYSTEM` 和本机 `Administrators` 组可以出现；`Everyone`、`Users`、`Authenticated Users` 一律拒绝。TeamUp 不会替你修改权限，请用 `icacls` 去掉其他账户的访问权，或把客户端放回默认的 `%LOCALAPPDATA%\TeamUp` 位置：
  ```powershell
  icacls "$env:LOCALAPPDATA\TeamUp" /reset /T
  icacls "$env:LOCALAPPDATA\TeamUp" /inheritance:r /grant:r "$(whoami):(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
  ```
  两行都要按顺序执行：`/inheritance:r` 只移除继承来的条目，`/grant:r` 只替换它点名的账户，所以直接添加的条目必须先 reset 才会消失。如果 `TEAMUP_SOCKET` 指向别处，请把路径换成实际存放 `client.sock` 的目录，然后重启客户端。目录或端点文件尚不存在不算问题：客户端会自行创建，检查只会拒绝其他账户已经可读的内容。
- **`TeamUp Client is unavailable`**：检查本机 `teamup-client serve` 是否正在运行、`$env:LOCALAPPDATA\TeamUp\client.sock` 是否存在，以及 MCP 里的 `TEAMUP_SOCKET` 路径是否与 `client.json` 完全一致。
- **`TeamUp Client did not answer in time`**：Client 太忙或卡住，没有及时回答。请求可能已经生效，重新发送之前请先查看房间。如果反复出现，请重启 Client。
- **新开的 Antigravity 对话返回 `member_retired`**，或者所有对话都显示成同一个成员：共用的 MCP 配置项固定了某个对话。见[如果你按本指南的旧版本配置过](#如果你按本指南的旧版本配置过)。
- **Antigravity 唤醒失败**：确认 `teamup-client` 进程环境中存在 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`（通过 Antigravity Sidecar 启动会自动注入）。
- 如果 DSH 唤醒失败，请确认组合包已安装，并在 Desktop 生成状态文件后重启本机 TeamUp Client。[DSH Desktop 安装与验证](dsh-desktop-wake.zh-CN.md)
- **查看在线状态一直是 `Unknown`**：确认你的 Session 已经加入至少一个团队房间；只有同房间成员的实时在线状态会下发给普通工作台。
