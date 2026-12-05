# 在 DeepSeek Harness Desktop 中设置唤醒

[English](dsh-desktop-wake.md)

`teamup-dsh-wake` 组合包可让本机 TeamUp Client 把房间里的 `@` 消息排入指定的 DeepSeek Harness Desktop 会话。请在运行 DSH Desktop 的同一台 [Mac](macos-teammate-quickstart.zh-CN.md) 或[原生 Windows 电脑](windows-native-client.zh-CN.md)上配置 TeamUp。安装使用 Desktop `0.2.2-rc.5` 自带的 `dsh` 命令，打包需要 TeamUp 仓库和 npm。也可以在另一台电脑上打包，再把归档复制到运行 DSH 的电脑上。

如需合并唤醒消息，请同时更新唤醒组合包和 TeamUp Client。安装后重新打开 DSH Desktop，等状态文件出现后再重启 TeamUp Client。旧版组合包仍会逐条投递提及消息。

## 安装组合包

先打开一次 DSH Desktop，让它初始化 `desktop` 配置，然后完全退出应用。在 TeamUp 仓库目录中运行对应系统的命令。如果 Desktop 安装在其他位置，请调整其内置命令的路径。[由 Desktop 管理的配置](../modules/mcp-client-v1.md#wake-delivery)会记录归档的绝对路径。只要组合包仍在使用，就把归档保留在该路径。

如果之前手动安装过插件，请在添加组合包之前，移除当时加到 `profiles/desktop/cordis.patch.yml` 的 `teamup-dsh-wake` 条目，以及手动复制到 `profiles/desktop/node_modules/teamup-dsh-wake` 的插件目录。

### macOS

```sh
dsh_home="${DSH_HOME:-$HOME/.dsh}"
bundle_dir="$dsh_home/teamup-wake-bundles"
mkdir -p "$bundle_dir"
npm pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination "$bundle_dir"
dsh="/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
"$dsh" plugin --profile desktop add "$bundle_dir/teamup-dsh-wake-0.1.2.tgz"
```

### Windows PowerShell

```powershell
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
$bundleDir = Join-Path $dshHome 'teamup-wake-bundles'
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
npm.cmd pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination $bundleDir
$dsh = Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd'
& $dsh plugin --profile desktop add (Join-Path $bundleDir 'teamup-dsh-wake-0.1.2.tgz')
```

## 接入并验证会话

1. 重新打开 DSH Desktop，检查 `DSH_HOME` 下是否出现 `teamup-wake.state.json`。未设置 `DSH_HOME` 时，macOS 的默认目录为 `~/.dsh`，Windows 的默认目录为 `%USERPROFILE%\.dsh`。请妥善保管状态文件，其中包含本机连接的鉴权令牌。
2. 等状态文件出现后，启动或重启本机 TeamUp Client。如果 DSH 使用自定义目录，请为 Client 设置同一个 `DSH_HOME`，或将 `client.json` 中的 `dsh_state` 设为状态文件的绝对路径。
3. 为目标 DSH 会话添加静态绑定。将 `session_key` 设为该会话的 DSH 会话 ID，并将 `harness` 设为 `dsh`。在会话的本机 MCP 配置中使用已安装的 `teamup-mcp` 命令，将 `TEAMUP_SOCKET` 设为 Client 配置里的 `socket_path`，将 `TEAMUP_BINDING_KEY` 设为该绑定的密钥，并将 `TEAMUP_DSH_SESSION` 设为同一个 DSH 会话 ID。
4. 请智能体调用 `teamup_register`，加入测试房间并确认看板。运行 `teamup-client sessions --config PATH` 确认该会话显示 `wake_capable: true`，其中 `PATH` 为 Client 配置的路径。在 TeamUp 中为该房间启用唤醒，请房间里的队友 `@` 对应的 DSH 成员，并确认消息出现在目标 DSH 会话中。

如果 TeamUp 返回 `wake_unsupported`，请确认绑定的工具类型为 `dsh`，并用 Desktop 自带的命令运行 `dsh plugin --profile desktop list`，检查组合包是否已列出。确认 Desktop 在 Client 读取的位置生成了状态文件，然后重启 TeamUp Client，再检查会话状态。

插件不可用时，可以继续通过同一个 MCP 连接调用 `teamup_notifications` 和 `teamup_mention_status`，手动查看提及消息。

## 卸载组合包

完全退出 DSH Desktop，用同一个内置命令运行 `dsh plugin --profile desktop remove teamup-dsh-wake`。卸载成功后即可删除归档。随后重新打开 DSH Desktop 并重启 TeamUp Client，刷新唤醒能力状态。
