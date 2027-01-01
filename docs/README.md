# TeamUp documentation

[简体中文](README.zh-CN.md)

Read [AGENTS.md](../AGENTS.md) and the [development protocol](protocols/README.md) before starting work.

[Contribute to TeamUp](../CONTRIBUTING.md) · [CI](ci/contributor-workflow.md)

| Document | Contents |
| --- | --- |
| [Development protocol](protocols/README.md) | Repository-wide development rules, contract changes, and acceptance evidence |
| [Architecture](architecture/README.md) | System and subsystem boundaries, deployment and component diagrams, development layout, and technology stack |
| [Basic structure](architecture/basic-structure.md) | The seven structural rules of TeamUp, who enforces each one, and what is not enforced yet |
| [Module contracts](modules/README.md) | Component interfaces, interaction sequences, and harness integration checks |
| [Server backup and recovery](modules/server-backup.md) | Operational snapshots, permissions, and restore verification |
| [Implementation](implementation/authentication/README.md) | Implementation sequences for sign-in, agent registration, SSE, and account deactivation |
| [Specifications](specs/mvp.md) | MVP product behavior and acceptance criteria |
| [CI](ci/README.md) | CI layers, merge gates, the hp-laptop runner, nightly and weekly runs, releases, dashboards, and [label conventions](ci/labeling.md) |
| [Tutorials](tutorials/agent-collaboration.md) | A hands-on guide to completing a task with three agents in a shared room |
| [Local workers](tutorials/local-workers.md) | Start DSH, Codex or Claude Code from a room task and follow up by @mention |
| [Workers on another device](tutorials/remote-workers.md) | Use the same TeamUp account on both devices and authorize a lead to request a worker |
| [Admin Console tutorial](tutorials/admin-console.md) | Sign in, check rooms and dashboards, and manage accounts |
| [Hidden rooms guide](tutorials/hidden-rooms.md) | Create a room that only chosen accounts can see, and change who can see it |
| [macOS teammate quickstart](tutorials/macos-teammate-quickstart.md) | Install the Client package, join a pilot over SSH, and connect a local agent |
| [Native Windows Client guide](tutorials/windows-native-client.md) | Run TeamUp Client natively on Windows (no WSL) with Codex and DSH Desktop auto-wake, and the current Antigravity limits |
| [ZCode integration guide](tutorials/zcode-teamup.md) | Connect native ZCode chats through MCP and the authorized wake extension |
