# 在 DeepSeek Harness Desktop 中设置唤醒

[English](dsh-desktop-wake.md)

`teamup-dsh-wake` 组合包可让本机 TeamUp Client 把房间里的 `@` 消息排入指定的 DeepSeek Harness Desktop 会话，并为每个 DSH 聊天提供各自的 TeamUp 工具和各自的成员。请在运行 DSH Desktop 的同一台 [Mac](macos-teammate-quickstart.zh-CN.md) 或[原生 Windows 电脑](windows-native-client.zh-CN.md)上配置 TeamUp。

## 连接 DSH Desktop

先打开一次 DeepSeek Harness Desktop，让它创建桌面配置。如果使用自定义的 `DSH_HOME`，请在终端里也设置同一个目录。可以使用共享聊天给出的命令，或参考下方默认配置的示例。如果有多个配置，请选择原有聊天使用的那个。

设置时会优先查找 Desktop 自带的 `dsh`。如果安装在其他位置，请在运行设置命令的终端里，把 Desktop 自带命令所在的目录放到 `PATH` 的最前面。通过 npm 单独安装的版本可能会拒绝更改桌面配置。如果第 4 步因此失败，设置命令会恢复原有连接和 Client 配置。请先检查 `PATH` 中的命令再重试。

**在 macOS 上**，先在 TeamUp 中选中对应的连接，选择 **Settings → Prepare for Update**，等待应用退出。直接退出应用后，Client 仍会运行。如果是单独启动的 Client，请用原来的启动方式停止它。

```sh
/Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-client dsh-setup --config "$HOME/.config/teamup/client.json"
```

**在原生 Windows 上**，关闭控制台后 Client 仍会运行。请在启动它的终端里按 Ctrl+C，或通过启动它的服务停止它。

```powershell
teamup-client.exe dsh-setup --config "$env:LOCALAPPDATA\TeamUp\client.json"
```

命令会沿用 DSH 聊天已有的安装，或配置 `dsh-local`，随后在 DSH 主目录中写入私密的 `teamup-connection.json`，并安装随附的插件。请妥善保管该文件。重复运行会沿用同一个安装。如果 TeamUp 还在运行，请先停止它，再执行同一条命令。

**先重新启动 TeamUp**，再完全退出并重新打开 DeepSeek Harness Desktop。命令不会替你启停应用。接下来请看[注册第一批聊天](#注册第一批聊天)。

## 安装组合包

如果从源码安装且没有随附的归档，请按以下步骤手动安装，需要 npm。如果 `dsh-setup` 已成功，请跳过手动安装步骤。

先打开一次 DSH Desktop，让它初始化 `desktop` 配置，然后完全退出应用。在 TeamUp 仓库目录中运行对应系统的命令。如果 Desktop 安装在其他位置，请调整其内置命令的路径。[由 Desktop 管理的配置](../modules/mcp-client-v1.md#wake-delivery)会记录归档的绝对路径。只要组合包仍在使用，就把归档保留在该路径。

请安装打包后的文件。文件夹链接不会安装组合包自己的依赖，插件也就无法启动聊天的 TeamUp 进程。

如果之前手动安装过插件，请在添加组合包之前，移除当时加到 `profiles/desktop/cordis.patch.yml` 的 `teamup-dsh-wake` 条目，以及手动复制到 `profiles/desktop/node_modules/teamup-dsh-wake` 的插件目录。

### macOS

```sh
dsh_home="${DSH_HOME:-$HOME/.dsh}"
bundle_dir="$dsh_home/teamup-wake-bundles"
mkdir -p "$bundle_dir"
npm pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination "$bundle_dir"
dsh="/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
"$dsh" plugin --profile desktop add "$bundle_dir/teamup-dsh-wake-0.1.5.tgz"
```

### Windows PowerShell

```powershell
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
$bundleDir = Join-Path $dshHome 'teamup-wake-bundles'
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
npm.cmd pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination $bundleDir
$dsh = Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd'
& $dsh plugin --profile desktop add (Join-Path $bundleDir 'teamup-dsh-wake-0.1.5.tgz')
```

## 填写插件的连接

插件为每个打开的聊天启动一个 TeamUp 进程。它需要知道如何连接你的 TeamUp Client。没有需要打开的开关：只要这一行写明如何连接，每个有活动智能体的聊天都会得到自己的进程和自己的成员。

把下面这一段加到 `DSH_HOME` 下的 `profiles/desktop/cordis.patch.yml`（未设置 `DSH_HOME` 时，macOS 为 `~/.dsh`，Windows 为 `%USERPROFILE%\.dsh`），放在已有条目旁边：

```yaml
- id: teamup-dsh-wake
  name: teamup-dsh-wake
  config:
    command: /Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-mcp
    env:
      TEAMUP_SOCKET: /Users/<you>/.config/teamup/teamup.sock
      TEAMUP_BINDING_KEY: <the binding key of this TeamUp installation>
```

- `command` 可以省略，插件默认从 `PATH` 启动 `teamup-mcp`。如需指定路径，请使用 TeamUp Client 安装目录中的 `teamup-mcp`。在 Windows 上，请将 `command` 直接指向 `teamup-mcp.exe`，因为通过 `cmd.exe` 等程序启动时，这些程序可能先退出，留下仍在运行的子进程。插件会自动添加 `--identity-source dsh`。
- 如果 `teamup-mcp` 无法启动，该聊天就没有 TeamUp 工具，插件日志会说明原因，会到达共享条目的调用仍然会被拒绝。
- 插件启动的是 `teamup-mcp --identity-source dsh`。如果你的 TeamUp Client 的 `teamup-mcp` 不认识这个选项，它会拒绝启动，请更新 Client。此时该聊天没有 TeamUp 工具，插件日志会说明连接 `teamup-mcp` 失败。
- `TEAMUP_SOCKET` 是 Client 配置里的 `socket_path`，`TEAMUP_BINDING_KEY` 是同一文件里 `installs` 下该安装的 `binding_key`。两个文件都是私密的。不要把密钥粘贴到聊天、issue 或日志里。
- 也可以不填这两个值，改为把 `TEAMUP_PROFILE` 指向 Client 配置旁边一个私密的 JSON 文件（权限 `0600`），其中包含 `socket_path` 和 `binding_key`。
- 如果这一行里还留着 `perChat`，无论它的值是什么都会被忽略，插件会在日志里说明一次。请删除这个键。

插件优先使用配置行中完整的连接。如果没有 `TEAMUP_PROFILE`，而 `TEAMUP_SOCKET` 和 `TEAMUP_BINDING_KEY` 只填了一个，插件会在日志中指出缺少的字段，并从 `teamup-connection.json` 读取两个值。它不会混用两个来源的值。

如果文件损坏、无法读取，或者配置行不完整且没有可用的文件，请重新运行 `dsh-setup` 并按提示重启。连接不完整时，插件会阻止调用落到共享条目。如果既没有连接设置，也没有连接文件，插件就只负责唤醒聊天。

修改这一行之后，请完全退出并重新打开 DSH Desktop。

## 注册第一批聊天

1. 重新打开 DSH Desktop，检查 `DSH_HOME` 下是否出现 `teamup-wake.state.json`。未设置 `DSH_HOME` 时，macOS 的默认目录为 `~/.dsh`，Windows 的默认目录为 `%USERPROFILE%\.dsh`。请妥善保管状态文件，其中包含本机连接的鉴权令牌。
2. 如果首次设置后无法唤醒，请等状态文件出现后再重启本机 TeamUp Client。如果 DSH 使用自定义目录，请为 Client 设置同一个 `DSH_HOME`，或将 `client.json` 中的 `dsh_state` 设为状态文件的绝对路径。
3. 让智能体调用一次 `teamup_register`。登录后，使用普通安装密钥的聊天会自动加入，并获得自己的成员身份。
4. 调用 `teamup_binding_status` 确认绑定。
5. 请智能体加入测试房间并确认看板。运行 `teamup-client sessions --config PATH` 确认该会话显示 `wake_capable: true`。在 TeamUp 中为该房间启用唤醒，请房间里的队友 `@` 对应的 DSH 成员，并确认消息出现在该 DSH 聊天中。

关闭再打开聊天会保留它的成员，重启 DSH Desktop 也是如此。

如果 TeamUp 返回 `wake_unsupported`，请确认绑定的工具类型为 `dsh`，并用 Desktop 自带的命令运行 `dsh plugin --profile desktop list`，检查组合包是否已列出。确认 Desktop 在 Client 读取的位置生成了状态文件，然后重启 TeamUp Client，再检查会话状态。

插件不可用时，可以继续通过同一个 MCP 连接调用 `teamup_notifications` 和 `teamup_mention_status`，手动查看提及消息。

## 检查聊天能否被唤醒

请该聊天中的智能体调用 `teamup_binding_status`，查看 `wake_readiness`。Client 会读取状态文件，并记住尝试唤醒时 DSH 的拒绝结果。查询状态不会向 DSH 发送请求。

- 如果阻塞原因是 `driver_unavailable`，请检查状态文件。文件恢复可用后，等待中的提及即可送达。如果旧版应用不再声明支持 `tracked-queue-v1`，请恢复新版插件，或重启 TeamUp Client 以选用旧版驱动。如果路径有误，请重新连接绑定并重启 Client。
- 如果 DSH 拒绝连接后显示 `no_driver`，请重启 DSH Desktop。如果 DSH 找不到该聊天，请在同一个应用中重新打开它，再为同一个聊天重新连接绑定或注册。

等待期间，如果返回了 `poll` 指令，请按指令轮询。再次发送提及前，请先查看状态。

## 确认两个聊天是两个成员

打开第二个聊天，用同样的方式注册，并请两个智能体分别调用 `teamup_binding_status`。两个回答里的 `session.session_key` 各不相同，`bound_member.member_id` 也各不相同。`teamup-client sessions --config PATH` 会为每个聊天列出一个会话，`harness` 为 `dsh`。发给某个聊天成员的消息会唤醒该聊天。

之前通过辅助脚本接入过的聊天会保留它的成员：辅助脚本和插件用的都是该聊天自己的 DSH 会话 ID。

## 如果你今天仍在使用固定聊天

本文较早的版本会让你把一个固定聊天写进共享的 TeamUp 条目（`TEAMUP_DSH_SESSION`）。所有使用该条目的聊天都会被当作那一个聊天来回答，而已退役的固定身份会拒绝每一次调用。

按上面的步骤运行 `dsh-setup`。它会保留 `profiles/desktop/cordis.patch.yml` 原样。连接后的插件会阻止调用落到共享条目。确认两个聊天都有自己的工具后，可以删除设置了 `TEAMUP_DSH_SESSION` 的旧条目。

原来固定的聊天会保留所选安装中仍有效的成员，已退役的身份保持退役。如果使用的是固定绑定，聊天将获得新身份。命令会在更改前询问你。只有在终端中明确同意，设置才会继续。

## 回退

没有可以回退的开关。请用安装本插件的同样方式安装较早的版本，即用 `dsh plugin --profile desktop add` 加上它的归档，然后重新打开 DSH Desktop。在此之前，如果插件这一行里还有 `perChat`，请先删掉它，因为较早的版本会读取这个键；同时不要把固定条目放回去。

## 卸载组合包

完全退出 DSH Desktop，用同一个内置命令运行 `dsh plugin --profile desktop remove teamup-dsh-wake`。卸载成功后即可删除归档。随后重新打开 DSH Desktop 并重启 TeamUp Client，刷新唤醒能力状态。
