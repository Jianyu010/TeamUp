# TeamUp Development View

## Current repository layout

```text
TeamUp/
├── AGENTS.md                      # Project invariants and required reading
├── README.md                      # Product overview, setup, and GitHub activity
├── LICENSE
├── dashboards/                    # Repository dashboards and metric definitions
├── client/
│   ├── macos/desktop/             # macOS Electron console and Client packaging
│   ├── windows/native-desktop/    # Unified native Windows Console shell
│   ├── shared/core/src/teamup_core/ # Transactional collaboration authority
│   └── shared/src/teamup_client/  # Shared Client runtime and console assets
├── server/
│   └── src/teamup_server/         # Team Server source
├── plugin/
│   ├── mcp/src/teamup_mcp/        # MCP tool adapter and wiring
│   └── skills/                    # Skills installed with the agent plugin
├── tests/                         # Source-mirrored and cross-component test suites
│   ├── client/                    # macOS shell and shared Client
│   ├── server/                    # Server
│   ├── plugin/                    # MCP tool adapter
│   └── scripts/                   # CI scripts
└── docs/
    ├── protocols/                 # Repository-wide development rules
    ├── architecture/               # System and subsystem design and technology choices
    ├── modules/                    # Component contracts and interaction sequences
    └── specs/                      # Product behavior and acceptance criteria
```

## Where implementation code belongs

| Directory | Modules and boundaries |
| --- | --- |
| `client/shared/core/src/teamup_core/` | Shared transactional state machine and sole owner of collaboration tables and migrations. The public API is independent of the host and communication provider. |
| `server/src/teamup_server/` | `gateway`, `collaboration`, and `presence` each expose a public interface. The collaboration facade forwards to the shared authority. The server startup entry point is the composition root. |
| `client/shared/src/teamup_client/` | Shared Client runtime. Binding authentication and establishment (`_bindings.py`), member-scoped delivery queueing and dispatch (`_delivery.py`), shared value/protocol types (`_binding_types.py`), session/IPC facade coordination (`_coordinator.py`), local IPC, Server API access, and notifications have separate responsibilities with acyclic imports enforced by boundary tests. The Client entry point (`main.py`) is the composition root and exposes a local protocol for CLI and MCP callers. The running Client also owns the desktop Console listener. The macOS launcher requests it through the owner-only local IPC interface. |
| `client/shared/harnesses/teamup_harnesses/` | Harness implementations of the Client's public Wake driver contract. They own harness-specific discovery, transport, and observation. Only the Client composition root imports the adapter package. Both source packages ship in the same Client wheel. |
| `client/macos/desktop/` | macOS Electron console. It packages the shared static UI and accesses the local Client through the [Client Console interface](../modules/client-console.md). The main process owns [desktop release checks and download destinations](../modules/client-console.md#desktop-client-updates-on-macos). |
| `client/macos/desktop/packaging/` | Stages the Client-only macOS archive, verifies its contents, and does not own the Client profile. |
| `client/windows/native-desktop/` | Native Windows Electron shell. The profile catalog discovers local launch configurations, the attachment adapter holds private loopback credentials, and the Workspace projection routes opaque session IDs back to their owning Client. The composition root only wires these components and the shared renderer. It uses the published [Client Console interface](../modules/client-console.md#native-windows-desktop), without direct access to Client databases or bindings. |
| `plugin/mcp/src/teamup_mcp/` | MCP entry point, tool names and schemas, and call translation. It uses the Client's public IPC wrapper to reach the local service. |
| `plugin/skills/` | Each workflow has a directory containing a `SKILL.md`. The corresponding code owners maintain tool schemas and authorization logic. |
| `dashboards/` | Dashboards and descriptions of their data sources. Dashboards that need private-network state query an authorized API. |

`server`, `client/shared`, and `plugin/mcp` are the three Python packages in the uv workspace. The Client and MCP entry points can be installed in the same workspace environment. Platform directories and the mirrored test layout follow the [development protocol](../protocols/README.md#client-platforms-and-test-layout).

## Dependencies and verification

- The Server and Client communicate over HTTPS and SSE. Each Python package is independent of the other. The MCP package calls only the Client's public IPC wrapper. The Client can receive events independently of the MCP package and skill files.
- Only Collaboration can access the application SQLite database. Each composition root depends on public interfaces exposed by production components. Keep composition roots out of other modules' dependencies. CI adds import boundary checks and contract tests for public interfaces with the first implementation.
- The API, MCP, and local IPC evolve independently. Providers of cross-process contracts own compatibility checks. Extend the published interfaces through their contracts and keep internal objects and database tables private.
