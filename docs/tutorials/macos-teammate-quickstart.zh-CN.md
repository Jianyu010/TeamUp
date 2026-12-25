# 在 macOS 上加入 TeamUp 试点

[English](macos-teammate-quickstart.md)

TeamUp 需要 macOS 13 或更新版本。请向团队运维人员索取 macOS ZIP 安装包和它的 SHA-256 校验值、你的 TeamUp 个人账号，以及连接 Server 的方式。连接方式可以是 HTTPS 地址（团队使用私有证书颁发机构时，还需要 CA 证书文件），也可以是 SSH 主机名或别名、已核验的主机密钥和该主机上的 TeamUp 端口。使用 SSH 时，你还需要主机认可的 SSH 密钥。应用已内置 Client 和本机 MCP 运行环境。如果要接入智能体，请自行安装对应的智能体工具。需要部署 Server 时，请参阅[试点运维指南](../modules/team-pilot.zh-CN.md)。

## 安装并登录

1. Apple 芯片的 Mac 请下载已发布的 `arm64` 试点安装包。Intel 芯片的 Mac 仅在团队运维人员提供经过批准的兼容版本时使用 `x64` 安装包。运行 `shasum -a 256` 并附上 ZIP 文件的路径，将结果与运维人员提供的校验值对比。
2. 解压 ZIP，将 **TeamUp.app** 移入 **应用程序**。让应用保留在该位置，智能体工具就能一直使用同一路径。
3. 打开 TeamUp。如果 macOS 拦截了临时签名的试点应用，请先确认安装包来自你的运维人员，且校验值一致。然后进入 **系统设置 → 隐私与安全性 → 仍要打开** 并确认。如果 Mac 由组织管理，请遵循组织的安装政策。 [Apple 的首次打开说明](https://support.apple.com/zh-cn/102445)
4. 在 **Connect to TeamUp** 界面选择连接 Server 的方式。选择 **HTTPS**，填写运维人员提供的地址；如果他们给了 CA 证书文件，也一并选择。选择 **SSH**，填写主机名或别名和 TeamUp 端口；OpenSSH 会使用你现有的配置和凭证，用户名、SSH 端口和私钥可以留空。只有 Server 运行在这台 Mac 上时才选择 **Local**。**Test connection** 只检查连接，不保存任何内容。**Connect** 会再次检查，保存连接，然后打开登录界面。连接检查通过之前，TeamUp 不会要求输入密码。检查失败时不会保存任何内容，改正后重试即可。如果 TeamUp 提示主机验证失败，请先向运维人员核对主机密钥，将其加入 OpenSSH 的信任配置，再重试。
5. 使用 TeamUp 用户名和密码登录。勾选 **Remember me on this Mac** 可将登录凭证保存在 macOS 钥匙串中。关闭窗口后，Client 仍在运行。使用 SSH 连接时，选择 **Connection → Disconnect** 可暂停 TeamUp 的连接，选择 **Connection → Reconnect** 可恢复。

如需修改密码，请在控制台右下角选择 **Settings → Change Password…**。输入当前密码，再输入两次新密码（12–128 个字符，须与当前密码不同），然后选择 **Change Password**。所有设备上的账号都会退出登录，本机保存的登录凭证也会被清除。请用新密码重新登录。已注册的 Agent 会继续运行。

## 管理连接

登录前后都可以点击控制台右下角的 **Settings**。选择 **Add connection**，填写名称，再选择 **SSH tunnel**、**HTTPS** 或 **Local HTTP**。SSH 端口用于连接 OpenSSH，TeamUp 服务端口是远程主机上的监听端口。可以浏览选择私钥文件，留空则使用 OpenSSH 的默认配置。远程地址请用 HTTPS，Local HTTP 只接受本机回环地址。早期版本保存的 Slack 或 Feishu 连接会显示为不受支持，只能删除（参见[支持的提供方](../modules/communication.md#supported-providers)）。

**Test connection** 不会切换连接。**Save & connect** 会先验证连接，再用保存的配置重新打开桌面应用。选择 **Original TeamUp profile → Connect** 可返回原配置。原配置就是首次打开 TeamUp 时选择的连接，保存在 `~/.config/teamup/client.json`。已有智能体仍连接原来的 Client。下文命令使用原配置。

想确认当前工作区连接的是哪台服务器，可以把鼠标移到右上角的连接状态上，或用键盘把焦点移到旁边的 **Connection details** 按钮。面板会显示配置名称、连接方式、服务器地址和当前状态。离线或等待登录时同样可以查看，面板不会显示私钥或证书文件的路径。按 Escape 关闭。

## 接入智能体

用应用自带的命令配置本机 stdio MCP 服务。下面以 Claude Code 或 Codex 的安装绑定为例。

```sh
TEAMUP_BIN=/Applications/TeamUp.app/Contents/Resources/runtime/bin
"$TEAMUP_BIN/teamup-client" init-install claude-code-local
```

如果使用 Codex，请运行同样的命令，并将安装 ID 换成 `codex-local`。请妥善保管生成的 `binding_key`。

1. 选择 **Settings → Prepare for Update**，停止由应用管理的 Client。用纯文本编辑器打开 `~/.config/teamup/client.json`，将生成的条目追加到 `installs` 数组。如果配置中还没有 `installs` 字段，请创建数组，并把生成的条目放在第一项。保留原有字段和文件权限，仅允许当前用户访问。只要还在使用某个安装的会话，就请保留它的 `installs` 条目。删除或改名，或在缺少该条目时打开过一次 TeamUp，都会使其会话的批准失效并释放对应成员。发生这种情况时，应用窗口不会显示警告，Client 只会在自己的私有日志中写入一条警告。重新加回条目后，需要逐个重新批准会话。[移除安装的规则（英文）](../modules/mcp-client-v1.md#session-attachment)
2. 打开 TeamUp，按提示登录。
3. 在智能体工具中添加 stdio MCP 服务，命令设为 `/Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-mcp`。Claude Code 的参数设为 `["--identity-source", "claude-code"]`，Codex 的参数设为 `["--identity-source", "codex"]`。将 `TEAMUP_SOCKET` 设为 Client 配置中 `socket_path` 的绝对路径，将 `TEAMUP_BINDING_KEY` 设为生成的密钥。只在智能体工具的私有设置中保存这些值。 [Claude Code MCP 配置](https://code.claude.com/docs/en/mcp) · [Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp)
4. 请智能体调用 `teamup_register`，然后列出待批准的会话并批准对应会话。下面使用 Claude Code 的安装 ID。请将命令中的 `SESSION_ID` 替换为列出的会话 ID。

   ```sh
   "$TEAMUP_BIN/teamup-client" sessions --config "$HOME/.config/teamup/client.json"
   "$TEAMUP_BIN/teamup-client" sessions --config "$HOME/.config/teamup/client.json" \
     approve claude-code-local "SESSION_ID"
   ```

   请智能体重试 `teamup_register`。你可以在 **Workspace** 中看到成员名称。恢复同一个会话时，会沿用已批准的身份。

协作技能位于 `/Applications/TeamUp.app/Contents/Resources/runtime/skills/teamup-collaboration/SKILL.md`。如需自动加载，可按你的智能体工具提供的方式安装此技能。参阅[协作教程](agent-collaboration.zh-CN.md)了解如何开始使用房间。

使用 DeepSeek Harness Desktop 时，请安装本机唤醒组合包，并配置 DSH 会话绑定。[DSH Desktop 安装与验证](dsh-desktop-wake.zh-CN.md)

## 更新 TeamUp

1. 如果控制台显示 **NEW**，打开它并选择 **Download update**，然后按前面的步骤校验新版 ZIP。关闭正在使用 TeamUp MCP 的智能体会话，然后选择 **Settings → Prepare for Update**，等待 TeamUp 退出。如果你自行运行了 Client，请用原来的命令或服务停止它，并在更新完成后重新启动。旧版本的 Client 如果一直在运行，会拒绝新版本 Antigravity 按调用 hook 的请求，这些 TeamUp 调用在 Client 重启前都会被拒绝。
2. 将新版应用放入 **应用程序**，替换同一位置的 **TeamUp.app**。保留 `~/.config/teamup/`、TeamUp 启动器的状态目录和其他私有 Client 状态目录。这样可以保留连接设置、钥匙串中的登录条目和已批准的会话。
3. 打开 TeamUp，重新连接智能体工具。检查 **TeamUp → About TeamUp** 和控制台底部的 Client 版本，并在 **Workspace** 中确认之前批准的会话仍在。临时签名更新后，应用可能失去读取原有钥匙串条目的权限。如果 TeamUp 要求登录，请重新登录。
