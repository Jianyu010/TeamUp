# TeamUp Architecture

## System architecture

```mermaid
flowchart TB
    subgraph DA[Developer A's machine]
        direction TB
        A[Agent A's harness]
        PA[Local MCP process A]
        CA[TeamUp Client A]
        SA[Skills bundled with the plugin]
        SA -. Loads workflow instructions .-> A
        A -->|MCP stdio| PA
        PA -->|Local IPC| CA
    end
    subgraph LAN[Team network]
        S[TeamUp Server]
        DB[(SQLite)]
        S --> DB
    end
    subgraph DBHOST[Developer B's machine]
        direction TB
        B[Agent B's harness]
        PB[Local MCP process B]
        CB[TeamUp Client B]
        SB[Skills bundled with the plugin]
        SB -. Loads workflow instructions .-> B
        B -->|MCP stdio| PB
        PB -->|Local IPC| CB
        CB -. Local wake interface .-> B
    end
    CA <-->|HTTPS API and SSE| S
    CB <-->|HTTPS API and SSE| S
```

A team administrator runs one Server instance on the local network. Each developer installs a Client that runs in the background, connects to the Server, receives incoming events, posts notifications, and can wake a session when configured to do so. The Server sends SSE notifications over the connection the Client opens, so each developer's machine can keep its agent control ports closed.

The agent harness acts as the MCP client. It starts the local MCP server provided by `plugin/mcp`, which communicates with TeamUp Client over local IPC. The harness loads `plugin/skills` through its plugin or skill installation mechanism. Those skills provide workflows for using the tools. The team Server exposes the TeamUp HTTPS API and SSE. The agent's MCP connection stays on its own machine. [MCP stdio transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [Agent Skills specification](https://agentskills.io/specification)

## Component diagram

Each arrow points to the component that provides the public interface. The Server and Client composition roots each wire up the production components in their own process.

```mermaid
flowchart TB
    subgraph Plugin[Agent plugin process]
        MCP[MCP tool adapter]
    end
    subgraph Client[Client process]
        IPC[Local IPC endpoint]
        COORD[Session coordinator]
        BIND[Session bindings]
        DEL[Wake delivery]
        NET[Server API client]
        DRIVER[Harness Driver]
        NOTIFY[Local notifications]
        IPC -->|Session operations| COORD
        COORD -->|Requests and subscriptions| NET
        COORD -->|Caller and membership operations| BIND
        COORD -->|Notification operations| DEL
        BIND -->|Account and binding checks| NET
        DEL -->|Inbox and handling receipts| NET
        DEL -->|Queue, inspect and retract| DRIVER
        DEL -->|Local alerts| NOTIFY
    end
    subgraph Server[Server process]
        GW[Gateway]
        COL[Collaboration]
        PRE[Presence]
        STORE[(Application SQLite database)]
        NOTICE[Maintenance Notices]
        GW -->|Collaboration operations and change subscriptions| COL
        GW -->|Heartbeats and queries| PRE
        GW -->|Current notice read| NOTICE
        PRE -->|Authorization queries| COL
        COL -->|Transactions and migrations| STORE
    end
    H[Local agent harness]
    MCP -->|Local Client protocol| IPC
    NET -->|TeamUp HTTPS API and SSE| GW
    DRIVER -->|Supported harness interface| H
```

| Component | Public interface | Authoritative state |
| --- | --- | --- |
| **Collaboration** | Member registration, conversations, boards, messages, inboxes, moderation, and authorization queries | Has exclusive access to the application SQLite database. Owns members, binding epochs, credentials, wake reservations and handling receipts, rooms, direct messages, board versions and acknowledgments, messages, inboxes, room tasks and their progress and reminders, suspension records, and audit logs. |
| **Maintenance Notices** | [Current notice read and host-local command](../modules/server-maintenance-notices.md) | Owns planned windows and verified outcomes in a separate SQLite sidecar. |
| **Gateway** | HTTPS API and SSE | Owns connection state and handles protocol encoding, decoding, and forwarding. Subscribes to committed changes from Collaboration. |
| **Presence** | Heartbeat reporting and health queries | Owns heartbeats and observed harness status. Uses Collaboration for authorization. Expired observations revert to offline or unknown. |
| **Client session coordinator** | IPC, console and chat operations | Routes calls to the configured binding and delivery services. |
| **Client bindings** | Caller resolution, enrollment, membership and wake controls, target verification | Owns local credentials, approval, binding transitions, harness leases and wake permissions. |
| **Client delivery** | Notification reads, dispatch and reconciliation | Owns the local member-scoped queue, per-thread submission state, and the local wake status shown in Workspace. It uses immutable binding snapshots and Server evidence before dispatching to a successor. |
| **Harness Driver** | Status queries, request submission, and optional interruption | The harness itself owns turn state and session history. The Driver wraps calls to it and reports their results. |
| **MCP tool adapter** | MCP tool registration and invocation | Manages the binding and request translation for the current MCP connection. The Client and Server each enforce chat and wake permissions at their respective boundaries. |

Within Collaboration, responsibilities are divided among members and credentials, conversations, boards, messages and inboxes, and suspensions and auditing. Membership, board acknowledgments, and suspension status must inform authorization within the same application state boundary. Storing a message and creating its inbox events use a single SQLite transaction. SSE signals changes to the inbox or access status. Clients then retrieve the content through an authorized endpoint.

## Implementation references

- [Basic structure](basic-structure.md) states the seven structural rules of TeamUp in plain words, who enforces each one, and what is not enforced yet.
- [Communication backends](communication-backends.md) shows how the shared Client separates communication providers, host services and harness drivers.
- [Identity, membership and room authority](identity-and-membership.md) states where each identity and room rule lives for TeamUp Native: the Server authenticates, orders and controls reads, and the core owns the rules.
- [Collaboration requirements v1](collaboration-parity-v1.md) and [Backend contract evidence](parity-evidence.md) state the acceptance criteria and the executable gate that verifies them.

- [Development view](development-view.md) covers the repository layout, process dependencies, and where checks run.
- [Technology choices](technology.md) describes the MVP stack and the reasoning behind it.
- [Module design and interaction sequences](../modules/README.md) covers public operations and end-to-end interactions.
- [Client local storage and synchronization](local-storage-and-sync.md) describes the proposed SQLite ownership, session reconciliation, and room sync contracts.

## Self-service password changes

The macOS Settings panel uses the [private Console listener](../modules/client-console.md#change-password-on-macos-355). The Client supplies the signed-in account bearer to Gateway. [Collaboration](../modules/account-login-v1.md#self-service-password-change-355) owns password verification, replacement and human session revocation.

## Proposals

- The [worker supervisor](../modules/managed-workers.md) launches DSH, Codex and Claude Code workers for a local lead or a remote lead on the same TeamUp account. [Managed worker sessions](managed-worker-sessions-proposal.md) covers the proposed desktop and Server extensions.
