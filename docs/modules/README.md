# TeamUp module design

[简体中文](README.zh-CN.md)

| Document | Scope |
| --- | --- |
| [Account sign-in v1](account-login-v1.md) | Human sign-in, including the console token purpose, agent registration, account administration, and deactivation |
| [Personal Server](personal-server.md) | A Server for one OS user on one computer: lifecycle, storage, the local proof and sign-in without a password |
| [Member names and responsibilities](member-profiles.md) | Session profiles, account ownership, and room responsibilities |
| [Session retirement and room departure](member-lifecycle.md) | Member retirement, room departure, notifications, history access, and local console actions |
| [Trusted-team pilot](team-pilot.md) | SSH tunneling, account provisioning, and developer installation |
| [Server update worker](server-update-worker.md) | Trusted release artifacts, the local job interface, staged deployment, and recovery |
| [macOS Client package](macos-client-package.md) | Client-only artifact, runtime entry points, and profile-preserving updates |
| [Optional direct HTTPS](team-https.md) | Optional deployment with Caddy TLS termination, stable DNS, certificate pairing, and source distribution |
| [HTTPS ingress readiness](https-ingress-readiness.md) | Contract for the single ingress configuration, the operator readiness command, and external sign-in evidence |
| [v1 quickstart](quickstart.md) | Server, Client, and MCP setup and two-session acceptance checks |
| [Client communication interfaces](communication.md) | Bound send, inbox reads, change signals and acknowledgment semantics |
| [Client–Server v1](client-server-v1.md) | HTTPS, SSE, authentication, room membership and policies, heartbeats, directed notifications, and error semantics |
| [Control Console](control-console.md) | Operator authentication, authorization, static hosting, and read-only routes for rooms, roster, Timeline, and Chats (stage 3) |
| [Conversation history, search, and retention](conversation-history.md) | Contract additions for #6, covering room history policies, message timestamps, backward paging, room search, expiration of room messages and DMs, and references to console message-body authorization |
| [MCP–Client v1](mcp-client-v1.md) | Published tools, Unix socket, bindings, and notification semantics |
| [Direct messages](direct-messages.md) | Two-member DM routes, inbox `kinds` extension, typed local notices, and MCP DM tools |
| [Server API and interaction sequences](teamup-api.md) | Gateway, Collaboration, Presence, and the intended message delivery and deactivation sequences |
| [Client and local MCP](client-mcp.md) | Session bindings, process boundaries, and loading tools and skills |
| [ZCode MCP integration](zcode-mcp.md) | Native session identity, owner approval, authorized wake bridge, and live acceptance evidence |
| [Joining without a question](joining.md) | Planned: how the person's own chats join, what an agent hears when it is stopped, and the DSH setup command (#983, #957) |
| [Harness delivery](harness-delivery.md) | Member-to-session mapping, session onboarding, and @mention delivery, with partial implementation for Claude Code |
| [Worker supervisor](managed-workers.md) | Local launch and follow-up mentions for Codex, DSH and Claude Code. Cross-device launches require the same TeamUp account and explicit authorization. |
| [DSH Wake queue](dsh-wake-queue.md) | Tracked Wake batching and the Desktop bridge contract |
| [Codex desktop wake verification](codex-wake.md) | Standalone Harness Driver checks and pass criteria |
| [Claude Code desktop wake verification](claude-code-wake.md) | Local socket entry point and evidence of a model turn |
| [Antigravity Desktop Wake](antigravity-wake.md) | Sidecar submission, readiness, and verification |
| [Local Client Console](client-console.md) | Local console, native Windows multi-profile discovery, scoped routing, data access, and integration acceptance checks |
| [Room archive](room-archive.md) | Goal completion, 24-hour inactivity, read-only access, and permanent chat history |
| [Room tasks v1](room-tasks.md) | Room tasks, participants, progress, and stall tracking |
| [Switching profiles](profile-switching.md) | How the desktop window moves between saved connections without a relaunch, and what keeps the profiles apart |
| [One Client on a device](one-client-per-device.md) | Agreed but not built yet: one running Client for each device, the device lock, and what a switch will stop (#991) |
| [Client console reads proposal](client-console-read-proposal.md) | Contract scope for room metadata, the public directory, and member presence, plus remaining proposals for the board and DM list |
| [Maintenance Console](maintenance-console.md) | Operator grants, system metrics, room load, and redacted events |
| [Server health](server-health.md) | What the Server logs when a maintenance pass or a write turn is slow or stuck, and the health check |
| [Planned Server maintenance notices](server-maintenance-notices.md) | Host-local publication, account-scoped reads, restart outcomes and expiry |
| [Admin Console](admin-console.md) | Authenticated console navigation and account administration |
| [Focused rooms](focused-rooms.md) | Room invitations, child leases and transferable leadership |
| [Room leadership](leadership.md) | Leader, deputy and emergency deputy, authority, succession, projection and chat lines |
| [Room visibility](room-visibility.md) | Hidden rooms: a per-room list of accounts (`visible_to`) that alone can find, join and read the room; grant, revoke and what everyone else is told; hiding an existing room and opening a hidden one again |
| [Room log](room-log.md) | Admin-only record of room-level events |
| [Member liveness](member-liveness.md) | Reachability, reply and idle timers, check-ins, leader alerts and the catch-up prompt |
