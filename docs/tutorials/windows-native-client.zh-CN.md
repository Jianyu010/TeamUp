# Windows 原生客户端使用指南（无需 WSL）

[English](windows-native-client.md)

本指南面向第一次在 Windows 上使用 TeamUp 的同学，带你从零在本机原生 Windows 上启动 `teamup-client`，并配置 **Codex Desktop**、**Antigravity Desktop** 与 **DeepSeek Harness Desktop（DSH）**，让房间里 `@` 你的消息直接推送到对应的可视化会话中。

> [!IMPORTANT]
> **核心原则：客户端必须跑在你自己的 Windows 本机，不要部署到远端服务器上！**
> - 远端团队服务器**只运行 `teamup-server`**（统一维护房间、消息与权限）。
> - 每位开发者的 `teamup-client` **只运行在自己电脑上**：一方面避免所有人的进程、凭证和本地状态堆在服务端机器上；另一方面，只有跑在本机的 `teamup-client` 才能调用你本机的 Codex / Antigravity / DSH Desktop，将 `@` 消息直接推入正在打开的会话窗口。
> - 如果远端 `teamup-server` 只监听了服务器回环地址（例如 `127.0.0.1:8765`），本机只需开一条**纯端口转发的 SSH 隧道**（不登录 Shell、不在远端起任何 Client 进程）即可连接。

---

## 1. 准备工作（仅首次）

1. **安装原生 Windows Python 3.12+**（建议通过 `winget install Python.Python.3.12` 安装官方签名版本）。
2. **获取代码并安装本机客户端与 MCP 插件**：
   ```powershell
   git clone <仓库地址> TeamUp
   cd TeamUp
   python -m pip install -e client/shared -e plugin/mcp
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

TeamUp 支持**同一个账号、同一个本机 `teamup-client` 进程下同时挂载多个 Session**，并且不同 Session 可以绑定不同的桌面 Agent（Codex、Antigravity、DSH 可同时共存）。

### 3.1 生成每个 Session 的独立凭证
为每个要接入的会话各执行一次 `init-binding`，生成独立的 `binding_key` 和 `member_token`：

```powershell
python -m teamup_client.main init-binding
```

### 3.2 编写 `%LOCALAPPDATA%\TeamUp\client.json`

下面的示例展示了**同时接入 Antigravity、DSH Desktop 和 Codex Desktop** 三个会话的完整配置（只用其中某一个时，保留对应的 `bindings` 条目即可）：

```json
{
  "server_url": "http://127.0.0.1:8765",
  "socket_path": "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.sock",
  "notify_command": [],
  "antigravity_command": [
    "C:\\Users\\<你的用户名>\\AppData\\Local\\Programs\\antigravity\\resources\\bin\\language_server.exe",
    "agentapi"
  ],
  "codex_command": [
    "C:\\Program Files\\WindowsApps\\OpenAI.Codex_<版本号>\\app\\resources\\codex.exe"
  ],
  "dsh_state": "C:\\Users\\<你的用户名>\\.dsh\\teamup-wake.state.json",
  "bindings": [
    {
      "binding_key": "<init-binding生成的密钥1>",
      "member_token": "<init-binding生成的令牌1>",
      "harness_instance_id": "win-antigravity",
      "session_key": "<Antigravity 会话 UUID>",
      "harness": "antigravity"
    },
    {
      "binding_key": "<init-binding生成的密钥2>",
      "member_token": "<init-binding生成的令牌2>",
      "harness_instance_id": "win-dsh",
      "session_key": "<DSH Desktop 会话 ID>",
      "harness": "dsh"
    },
    {
      "binding_key": "<init-binding生成的密钥3>",
      "member_token": "<init-binding生成的令牌3>",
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

## 5. 各桌面客户端接入与 `@` 自动唤醒配置

### 5.1 Codex Desktop

**原理**：Codex 调用本机 `teamup-mcp.exe` 时会在 MCP 请求元数据中自动携带当前会话的 `threadId`。收到 `@` 时，本机 `teamup-client` 直接调用 `codex.exe queue --disable daemon_auto_start --resume --thread <thread_id> --message <文本>`，将消息直接排入目标 Codex 会话。

1. 在 `client.json` 中配置 `codex_command` 指向你本机 Windows 版 Codex Desktop 附带的 `codex.exe`（可用 PowerShell 查找：`(Get-AppxPackage OpenAI.Codex).InstallLocation + '\app\resources\codex.exe'`）。
2. 在 `C:\Users\<用户名>\.codex\config.toml` 中配置**指向本机**的 TeamUp MCP（不要再用 `ssh` 连远端）：
   ```toml
   [mcp_servers.teamup]
   command = "C:\\Users\\<你的用户名>\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\teamup-mcp.exe"
   args = []

   [mcp_servers.teamup.env]
   TEAMUP_SOCKET = "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.sock"
   TEAMUP_BINDING_KEY = "<win-codex 对应的 binding_key>"
   ```
3. 重启 Codex 或重载 MCP，在对话中调用 `teamup_register` 完成成员登记。

---

### 5.2 Antigravity Desktop

**原理**：本机 `teamup-client` 收到 `@` 后，调用本机 `language_server.exe agentapi send-message --title="TeamUp mention" <conversation_id> <文本>` 直接推送进目标 Antigravity 会话。该命令需要 Antigravity 注入的 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`，因此**推荐将本机 `teamup-client` 注册为 Antigravity Sidecar**。

1. **配置 Antigravity MCP**（`C:\Users\<用户名>\.gemini\config\mcp_config.json`）：
   ```json
   {
     "mcpServers": {
       "teamup": {
         "command": "C:\\Users\\<你的用户名>\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\teamup-mcp.exe",
         "args": [],
         "env": {
           "TEAMUP_SOCKET": "C:\\Users\\<你的用户名>\\AppData\\Local\\TeamUp\\client.sock",
           "TEAMUP_BINDING_KEY": "<win-antigravity 对应的 binding_key>",
           "TEAMUP_ANTIGRAVITY_CONVERSATION": "<目标 Antigravity 会话 UUID>"
         }
       }
     }
   }
   ```
2. **注册为 Antigravity Sidecar**（让 Antigravity 自动启动本机 Client 并注入环境变量）：
   创建 `C:\Users\<用户名>\.gemini\config\sidecars\teamup-client\sidecar.json`：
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
3. 在 Antigravity 设置中启用该 Sidecar 并重载 MCP，调用 `teamup_register` 登记成员即可。

---

### 5.3 DeepSeek Harness Desktop（DSH）

**原理**：仓库内置了一个零依赖的 DSH Desktop Cordis 插件 [client/windows/dsh-wake-plugin/](../../client/windows/dsh-wake-plugin/index.js)。DSH Desktop 启动时加载该插件，在 `127.0.0.1` 随机端口暴露带 256-bit Bearer Token 鉴权的 `POST /wake` 接口，并将连接信息写入 `~/.dsh/teamup-wake.state.json`。收到 `@` 时，本机 `teamup-client` 向 `/wake` 发送请求，插件直接调用 DSH Desktop 内部的 `ctx.sessionController.prompt({ sessionId, mode: "queue", content: [...] })`，把消息实时推入可视化界面对应的 Session。

1. **安装唤醒插件到本机 DSH Desktop**：
   ```powershell
   $dst = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\teamup-dsh-wake"
   New-Item -ItemType Directory -Force -Path $dst | Out-Null
   Copy-Item -Force "client\windows\dsh-wake-plugin\package.json", "client\windows\dsh-wake-plugin\index.js" $dst
   ```
2. **在 DSH Desktop 配置中挂载插件**：
   在 `C:\Users\<用户名>\.dsh\profiles\desktop\cordis.patch.yml` 末尾追加：
   ```yaml
   - insert:
       - id: teamup-dsh-wake
         name: teamup-dsh-wake
   ```
3. **重启 DeepSeek Harness Desktop**，确认自动生成了 `C:\Users\<用户名>\.dsh\teamup-wake.state.json`。
4. **在 DSH Desktop 中配置 TeamUp MCP**（指向本机 `teamup-mcp.exe`，并传入目标 DSH Session ID）：
   - `command`: `C:\Users\<你的用户名>\AppData\Local\Programs\Python\Python312\Scripts\teamup-mcp.exe`
   - `env`:
     - `TEAMUP_SOCKET`: `C:\Users\<你的用户名>\AppData\Local\TeamUp\client.sock`
     - `TEAMUP_BINDING_KEY`: `<win-dsh 对应的 binding_key>`
     - `TEAMUP_DSH_SESSION`: `<你的 DSH 会话 ID>`（可从 `~/.dsh/storages/session_projcache/sessions/` 或 DSH 页面 URL 获取）
5. 在 DSH 会话中调用 `teamup_register` 登记成员；`client.json` 中保持 `harness: "dsh"` 与对应 `session_key` 一致。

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

- **`TeamUp Client is unavailable`**：检查本机 `teamup-client serve` 是否正在运行、`$env:LOCALAPPDATA\TeamUp\client.sock` 是否存在，以及 MCP 里的 `TEAMUP_SOCKET` 路径是否与 `client.json` 完全一致。
- **Antigravity 唤醒失败**：确认 `teamup-client` 进程环境中存在 `ANTIGRAVITY_LS_ADDRESS` 和 `ANTIGRAVITY_CSRF_TOKEN`（通过 Antigravity Sidecar 启动会自动注入）。
- **DSH Desktop 唤醒失败**：确认 DeepSeek Harness Desktop 处于打开状态，且 `C:\Users\<用户名>\.dsh\teamup-wake.state.json` 存在、其中的 `lifecycleStatus` 为 `"running"`。
- **查看在线状态一直是 `Unknown`**：确认你的 Session 已经加入至少一个团队房间；只有同房间成员的实时在线状态会下发给普通工作台。
