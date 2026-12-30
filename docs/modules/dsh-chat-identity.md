# DSH chat identity

Proposal for [#957](https://github.com/Jianyu010/TeamUp/issues/957). It is not released: the per-chat route described here is off by default until the code ships, and nothing on this page changes behavior for an existing setup.

Startup, binding, the socket protocol and wake delivery stay in [MCP–Client v1](mcp-client-v1.md). This page defines how a DeepSeek Harness (DSH) Desktop chat is identified for each TeamUp tool call, and what the answers and errors are.

## The problem this fixes

DSH Desktop runs one `teamup-mcp` process per profile, shared by every chat. DSH removes `DSH_*` names from an MCP server's environment and passes only the tool name and arguments with a call, so a shared process cannot tell which chat is calling. `dsh_session()` therefore takes the ID from `TEAMUP_DSH_SESSION`, and every chat that uses that entry is answered as the pinned chat. A retired pin answers `member_retired` in every chat.

## How the calling chat is identified

TeamUp's DSH plugin starts **one `teamup-mcp` process for each live chat**, in that chat's own DSH scope, and writes `TEAMUP_DSH_SESSION` into that process's environment with the chat's DSH session ID, read from the chat's own agent. The plugin vouches for the ID; DSH supplies it; the model supplies nothing. The process sends the Client the session reference `{"kind": "dsh", "id": "<chat session ID>"}` with every call.

- The plugin launches `teamup-mcp --identity-source dsh`. In that mode identity comes only from `TEAMUP_DSH_SESSION`; a missing value fails the call instead of falling back to another source. `DSH_SESSION_ID` is not a source in this mode: DSH removes `DSH_*` from a child's environment, and the plugin must not copy it back.
- Autodetection keeps reading `TEAMUP_DSH_SESSION` or `DSH_SESSION_ID` for existing setups. When both are set and differ, the call is refused with an error that names the conflict; neither wins silently.
- A chat ID inside tool arguments has no effect. No tool has a chat-ID parameter, and a `teamup_authorization` argument outside the [Antigravity per-call profile](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype) stays `invalid_request`.
- TeamUp never answers from the most recently active chat, and never infers a chat from an earlier call.
- No per-chat edit of the shared profile is needed. All chats of one profile use one installation key, and each chat's member is assigned per session ID under the normal approval policy.

TeamUp's plugin owns the MCP transport to the per-chat process. DSH's own MCP bridge cannot be mounted per chat by an installed bundle, so the plugin speaks MCP over stdio itself and registers the process's tools in that chat's scope. Where a shared entry with the same server name exists, the per-chat tools shadow it in each chat; a call that would resolve to a shared entry is refused by the plugin before it leaves DSH.

## What each operation does for that chat

`teamup_register`, `teamup_binding_status`, `teamup_release_binding`, `teamup_retire_identity`, `teamup_connect_binding`, `teamup_release_wake`, `teamup_connect_wake` and every room, task and message tool act on the chat that owns the process. Registration is per chat and safe to retry; a chat that has never been approved gets `session_pending`; releasing or retiring affects that chat's member only. A reopened chat keeps its DSH session ID and therefore its member.

## Wake

Wake does not travel through the per-chat process. The binding's `session_key` for `harness: "dsh"` is the chat's DSH session ID, and the Client's DSH Driver posts to the wake plugin's loopback bridge with that ID, as [Wake delivery](mcp-client-v1.md#wake-delivery) describes. A mention for a chat's member therefore wakes that chat.

- A chat that cannot be woken may still register. Its `teamup_binding_status` says that wake is not available and why, through the existing `wake_capable`, `wake_readiness` and driver fields.
- A chat that is not open has no live agent and cannot be woken; the bridge refuses it, and the route must not create a binding for a chat that cannot be woken.

## Answers and errors

| Situation | Answer |
| --- | --- |
| Per-chat process, no chat ID in its environment | `invalid_request`, naming the cause (DSH supplied no chat ID) and the way forward (use the per-chat TeamUp entry from TeamUp's DSH plugin). No session is created and no approval is requested. |
| Two chat IDs that disagree | `invalid_request`, naming the conflict. No session is created. |
| A chat ID in tool arguments | No effect; the call is answered for the calling chat. |
| This chat's identity was retired | `member_retired`, then: this chat's TeamUp identity was retired; a retired identity is not reused; start a new chat. |
| Shared entry, `TEAMUP_DSH_SESSION` pins a chat, that identity is retired | `member_retired`, then: the MCP entry that started this process pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and that chat's identity is retired; the pin is the cause, because every chat that uses this entry reaches TeamUp as the pinned chat, and reloading MCP changes nothing; a retired identity cannot be reused; the supported route is one `teamup-mcp` process per chat from TeamUp's DSH plugin. It never suggests opening a new chat, because that reaches the same pin. |
| Shared entry, live pin, route off | The unchanged result, plus one text block on `teamup_register`, `teamup_binding_status` and `teamup_release_binding`: this MCP entry pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and every chat that uses it is answered as that chat. |
| Route on, a call would reach a shared entry | Refused inside DSH by the plugin, before the call leaves. The message names the shared entry and says how to move off it. TeamUp receives nothing. |
| A call with no chat at all (no agent) | No per-chat process exists, so the plugin refuses it as above. |

The pin diagnostics only add text; they never select another chat. The binding key never appears in an answer, an error or a notice.

## Existing setups, and older versions

- **Off by default.** Without TeamUp's DSH plugin, or with its per-chat mode switched off, behavior is exactly what it is today: one shared process, autodetection, and a pin that keeps working with the notices above.
- **Moving off the pin.** The pinned chat keeps its member: its identity is the same DSH chat ID before and after. Other chats get their own members.
- **Older Client.** The `dsh` session kind and `harness: "dsh"` already exist, so no Client change is required and an older Client works unchanged.
- **Older plugin.** A `teamup-mcp` that does not know `--identity-source dsh` refuses to start. The per-chat process then fails to start, the chat has no TeamUp tools, and no call is ever answered as another chat.
- **Older DSH.** Without the plugin nothing changes.

## Child agents and forks

A child agent or a forked chat has its own DSH session ID, so it is its own chat. It inherits nothing, it is not registered automatically, and a mention for its member is not delivered to its parent. Whether it gets TeamUp tools at all is off by default and is a plugin setting.

## The binding key

The binding key is never printed in an answer, an error or a notice. It is not placed in a chat's environment where a profile path can replace it: `TEAMUP_PROFILE` lets the process read a private file instead of environment variables. This limit is stated openly: a shell that runs as the same user can read the file that holds the key, whatever the route does with environments.

## Going back

Turning the per-chat route off restores the shared process and the pin. Each chat keeps its member, because its identity is its DSH chat ID under both routes.

## What this contract does not promise

- That a model chooses the tool: the identity comes from DSH, so no model can change it, but the proof for this proposal issued its tool calls from a harness rather than from a model.
- A fixed start-up time or memory figure: in the proof a chat's tools appeared about a quarter of a second after the chat opened, and one `teamup-mcp` process peaked at about 56 MiB. Both are observations, not limits.
- Wake behaviour beyond what [MCP–Client v1](mcp-client-v1.md#wake-delivery) already defines.

## Evidence

The [finding](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208135734) and the [proof](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208887109) for this proposal were made on DSH Desktop 0.3.0-rc.4 with `main` at `204f2c382c252d0f068cbf3c1561e13c994732c4`. The proof ran in a throwaway DSH profile with a temporary Client and Server: two chats each got one process and registered at the same time as different members, both kept their members after a DSH restart, closing a chat ended its process, and a call that would have reached a shared entry was refused.
