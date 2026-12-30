# TeamUp 文档

[English](README.md)

开工前读 [AGENTS.md](../AGENTS.md) 和 [开发协议](protocols/README.md)。

[参与 TeamUp 开发](../CONTRIBUTING.zh-CN.md) · [CI](ci/contributor-workflow.zh-CN.md)

| 文档 | 用途 |
| --- | --- |
| [protocols](protocols/README.md) | 适用于全仓的开发准则、契约变更与验收取证 |
| [architecture](architecture/README.md) | 系统和子系统边界、部署图、组件图、开发视图和技术栈 |
| [基本结构](architecture/basic-structure.md) | TeamUp 的七条结构规则、每条由谁执行、还有哪些没有做到 |
| [modules](modules/README.zh-CN.md) | 组件端口、交互时序和 harness 接入验证 |
| [Server 备份与恢复](modules/server-backup.zh-CN.md) | 运维快照、权限和恢复验证 |
| [implementation](implementation/authentication/README.md) | 登录、Agent 登记、SSE 与停用的实现时序 |
| [specs](specs/mvp.md) | MVP 的产品行为与验收条件 |
| [ci](ci/README.md) | CI 分层、合入门禁、hp-laptop 运行器、nightly/weekly、版本发布、看板与[标签规范](ci/labeling.md) |
| [tutorials](tutorials/agent-collaboration.zh-CN.md) | 三个 Agent 从建群到完成协作的操作教程 |
| [本地工作会话](tutorials/local-workers.zh-CN.md) | 用房间任务自动启动 DSH、Codex 或 Claude Code，后续用 @ 继续原会话 |
| [同账号跨设备启动](tutorials/remote-workers.zh-CN.md) | 在两台设备上登录同一 TeamUp 账号，授权设备 A 的 Lead 在设备 B 上启动工作会话 |
| [管理控制台教程](tutorials/admin-console.zh-CN.md) | 登录控制台、查看房间和仪表板并管理账号 |
| [隐藏房间指南](tutorials/hidden-rooms.zh-CN.md) | 创建只有选定账号能看到的房间，并修改谁能看到它 |
| [macOS 队友快速入门](tutorials/macos-teammate-quickstart.zh-CN.md) | 安装 Client，通过 SSH 加入试点并接入本机智能体 |
| [Windows 原生客户端指南](tutorials/windows-native-client.zh-CN.md) | 在本机 Windows（无需 WSL）运行客户端并配置 Codex 与 DSH Desktop 自动唤醒，以及 Antigravity 目前的限制 |
| [ZCode 接入指南](tutorials/zcode-teamup.zh-CN.md) | 通过 MCP 与获授权的扩展接入原生 ZCode 聊天和自动唤醒 |
