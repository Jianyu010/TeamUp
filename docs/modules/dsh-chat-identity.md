# DSH chat identity

Proposal for [#957](https://github.com/Jianyu010/TeamUp/issues/957). It is not released: the per-chat route described here is off by default until the code ships. The identity of existing chats does not change; an existing setup gains the diagnostics and the refusals named below, and nothing else on this page changes its behavior.

Startup, binding, the socket protocol and wake delivery stay in [MCP–Client v1](mcp-client-v1.md). This page defines how a DeepSeek Harness (DSH) Desktop chat is identified for each TeamUp tool call, how that chat's process behaves, and what the answers and errors are.

## The problem this fixes

DSH Desktop runs one `teamup-mcp` process per profile, shared by every chat. DSH removes `DSH_*` names from an MCP server's environment and passes only the tool name and arguments with a call, so a shared process cannot tell which chat is calling. `dsh_session()` therefore takes the ID from `TEAMUP_DSH_SESSION`, and every chat that uses that entry is answered as the pinned chat. A retired pin answers `member_retired` in every chat.

## How the calling chat is identified

TeamUp's DSH plugin starts **one `teamup-mcp` process for each live chat**, in that chat's own DSH scope, and writes `TEAMUP_DSH_SESSION` into that process's environment with the chat's DSH session ID, read from the chat's own agent. The plugin vouches for the ID; DSH supplies it; the model supplies nothing. The process sends the Client the session reference `{"kind": "dsh", "id": "<chat session ID>"}` with every call.

- The plugin launches `teamup-mcp --identity-source dsh`. In that mode identity comes only from `TEAMUP_DSH_SESSION`; a missing value fails the call instead of falling back to another source. `DSH_SESSION_ID` is not read in that mode, so two sources cannot disagree there.
- Autodetection keeps reading `TEAMUP_DSH_SESSION` or `DSH_SESSION_ID` for existing setups. When both are set and differ, the call is refused with an error that names the conflict; neither wins silently. Today the pin wins silently, so this is a change for an existing setup that sets both.
- Chat IDs are compared exactly, including case.
- A chat ID inside tool arguments has no effect. No tool has a chat-ID parameter, and a `teamup_authorization` argument outside the [Antigravity per-call profile](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype) stays `invalid_request`.
- TeamUp never answers from the most recently active chat, and never infers a chat from an earlier call.
- No per-chat edit of the shared profile is needed. All chats of one profile use one installation key, and each chat's member is assigned per session ID under the normal approval policy.

The plugin speaks MCP to the per-chat process with the official MCP client library, which the bundle carries as its own dependency. An installed bundle cannot use DSH's own MCP client, so the plugin owns the transport; the client library keeps that part small. The bundle is installed from its packed tarball: a directory link does not install a bundle's dependencies, and then the plugin cannot start its transport and the reason is only in its log.

## Before switching on the per-chat route

Remove any shared TeamUp entry that pins a chat with `TEAMUP_DSH_SESSION` **before** switching `perChat` on. The plugin also installs a global DSH tool guard before starting any chat process. This guard is a second safeguard and works independently of the wake bridge.

The route requires a working `tools.guard`. If it is missing or throws during installation, the route stays off. The plugin starts no chat processes and registers no TeamUp tools. It logs the reason and the DSH version once. Without the guard it cannot prevent another bundle's shared entry from answering calls as the pinned chat.

## The process of a chat

| Situation | Rule |
| --- | --- |
| Start | The chat's TeamUp tools appear only after its process has started and listed them, within the start limit. If the start fails or takes longer, the chat has no TeamUp tools, and the plugin writes the reason to its log. It never falls back to the shared entry. A process that lists its tools after the limit is stopped together with everything it started, its list is never registered, and it counts as a failed start. |
| Crash | The tools stay registered. The next call starts a new process with the same chat ID, so the member stays the same. After `maxFailedStarts` failed starts in a row, the plugin stops trying until the chat is reopened, and later calls fail with an error that says so and names the last reason. A chat has one process at a time: a second call that arrives while the new process is starting waits for it, so a second connection with the same chat ID is never opened. The time a call waits for that start counts toward its call limit. If the start fails, the call ends with an error that says it was not sent; that is not the result-unknown error. |
| A call that was running when the process ended | It ends with an error that says the result is unknown and that the agent should check before repeating it. **The plugin never repeats a call by itself**, so a message cannot be sent twice. |
| No answer | Every call has the call limit. After it, the same result-unknown error. A late answer is dropped and never given to another call. |
| Cancelled call | The plugin passes the cancellation on to the process. What TeamUp has already done stands. |
| The chat closes or DSH ends | The plugin stops the process and everything it started. A process also ends by itself when its connection to the plugin closes. A process never serves another chat. |

The limits, and what they are based on:

- **Start limit: 10 seconds** (`startLimitMs`, default 10000) for the process to start and list its tools. In the proof a chat's process started and listed 50 tools in 250–470 ms, so 10 seconds leaves room for a slower machine, a cold interpreter and a busy Client, and still keeps a misconfigured chat from hanging.
- **Call limit: 300 seconds** (`callLimitMs`, default 300000). The Client's own budget for one call is 15 seconds and 60 seconds for a history read (`client/shared/src/teamup_client/ipc.py`), and DSH's own MCP bridge defaults to 60 seconds. A TeamUp call can also wait for the owner to answer a form, so the limit sits above those budgets. A call still waiting after the limit is cut with the result-unknown error, and what TeamUp already did stands.
- **Failed starts in a row: 3** (`maxFailedStarts`, default 3). A transient failure, such as a Client that is restarting, clears on the next try. Three failures with no successful start between them point at a standing problem, and stopping avoids a start loop. A successful start resets the count.

While the route is on, no call reaches the shared entry: not while a chat's process is starting, not after a failed start, and not from a child agent whose tools are off. In all three cases no per-chat tools exist, and the plugin refuses any TeamUp tool name that does not resolve to a per-chat process it started.

## What each operation does for that chat

`teamup_register`, `teamup_binding_status`, `teamup_release_binding`, `teamup_retire_identity`, `teamup_connect_binding`, `teamup_release_wake`, `teamup_connect_wake` and every room, task and message tool act on the chat that owns the process. Registration is per chat and safe to retry; a chat that has never been approved gets `session_pending`; releasing or retiring affects that chat's member only. A reopened chat keeps its DSH session ID and therefore its member.

The pending answer in the chat and the approval request the owner sees show the same session ID. A chat title is not part of this change.

Closing and reopening a chat keeps its binding. Mentions that arrive while it is closed stay pending and are delivered after it is opened again, under the usual rules. Nothing is created for it meanwhile, and nothing goes to another chat.

## Wake

Wake does not travel through the per-chat process. The binding's `session_key` for `harness: "dsh"` is the chat's DSH session ID, and the Client's DSH Driver posts to the wake plugin's loopback bridge with that ID, as [Wake delivery](mcp-client-v1.md#wake-delivery) describes. A mention for a chat's member therefore wakes that chat.

- **An open chat that cannot be woken may register.** Its `teamup_binding_status` says that wake is not available and why, through the existing `wake_capable`, `wake_readiness` and driver fields: no wake state or driver on the Client, wake permission withdrawn, or a bridge that is not reachable.
- **A chat without a live agent gets no process, no tools and no new binding.** That covers a chat that was never opened, a closed chat and a process that outlived its chat. The plugin does not start or register it, and the wake bridge refuses the ID. A binding that already exists stays, as the previous section says.

## Answers and errors

| Situation | Answer |
| --- | --- |
| Per-chat process, no chat ID in its environment | `invalid_request`, naming the cause (DSH supplied no chat ID) and the way forward (use the per-chat TeamUp entry from TeamUp's DSH plugin). No session is created and no approval is requested. |
| Autodetection, two chat IDs that disagree | `invalid_request`, naming the conflict. No session is created. |
| A chat ID in tool arguments | No effect; the call is answered for the calling chat. |
| This chat's identity was retired | `member_retired`, then: this chat's TeamUp identity was retired; a retired identity is not reused; start a new chat. |
| Shared entry, `TEAMUP_DSH_SESSION` pins a chat, that identity is retired | `member_retired`, then: the MCP entry that started this process pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and that chat's identity is retired; the pin is the cause, because every chat that uses this entry reaches TeamUp as the pinned chat, and reloading MCP changes nothing; a retired identity cannot be reused; the supported route is one `teamup-mcp` process per chat from TeamUp's DSH plugin. It never suggests opening a new chat, because that reaches the same pin. |
| Shared entry, live pin, route off | The unchanged result, plus one text block on `teamup_register`, `teamup_binding_status` and `teamup_release_binding`: this MCP entry pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and every chat that uses it is answered as that chat. |
| Route on, a call would reach a shared entry | Refused inside DSH, before the call leaves: the model sees a tool error with the message below, and TeamUp receives nothing. It carries no TeamUp error code. |
| A scope without an agent | There are no TeamUp tools at all. If a call for a shared entry's tool name arrives anyway, it gets the same refusal inside DSH. |

The refusal message inside DSH is: `TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it. Use the per-chat TeamUp entry, or remove the shared entry that sets TEAMUP_DSH_SESSION in the profile.`

The pin diagnostics only add text; they never select another chat. Neither the binding key nor the member token appears in an answer, an error or a notice.

## Settings

Both settings live in the plugin's row in the profile's `cordis.patch.yml`, the way the wake plugin's `statePath` is configured today. Both are off by default.

| Setting | Default | What it does |
| --- | --- | --- |
| `perChat` | `false` | Starts one TeamUp process per chat and refuses every TeamUp call that does not resolve to one. With it off, the plugin starts nothing and installs no refusal, so a shared entry keeps working. If the profile still has a TeamUp entry that pins a chat, remove that entry before you switch this off. Otherwise every chat acts as the pinned chat. |
| `childAgentTools` | `false` | Gives child agents and forks their own process and tools. It has no effect while `perChat` is off. |

The same row carries the launch (`command`, `args`, and `TEAMUP_PROFILE` or `TEAMUP_SOCKET` with `TEAMUP_BINDING_KEY`) and the limits: `startLimitMs` (default 10000), `callLimitMs` (default 300000) and `maxFailedStarts` (default 3). Each of the three must be a whole number above 0. With any other value the per-chat route does not start, the plugin writes the reason to its log, and no call falls back to the shared entry.

## Existing setups, and older versions

- **Off by default.** Without TeamUp's DSH plugin, or with `perChat` off, one shared process and autodetection stay in place, and a pin keeps working with the notices above. Two things change for such a setup: the notices on the three tools, and the refusal when `TEAMUP_DSH_SESSION` and `DSH_SESSION_ID` disagree.
- **Moving off the pin.** The pinned chat keeps its member: its identity is the same DSH chat ID before and after. Other chats get their own members.
- **Older Client.** The `dsh` session kind and `harness: "dsh"` already exist, so no Client change is required and an older Client works unchanged.
- **Older plugin.** A `teamup-mcp` that does not know `--identity-source dsh` refuses to start. The per-chat process then fails to start, the chat has no TeamUp tools, and no call is ever answered as another chat.
- **Older DSH.** Without the plugin nothing changes.

## Child agents and forks

A child agent or a forked chat has its own DSH session ID, so it is its own chat. It inherits nothing, it is not registered automatically, and a mention for its member is not delivered to its parent. What it gets depends on both settings:

| `perChat` | `childAgentTools` | A child agent or fork |
| --- | --- | --- |
| off | on or off | Nothing changes: it uses the shared entry like every other chat, and with a pin it is answered as the pinned chat, with the notice. |
| on | off | No TeamUp tools, and a call to the shared entry is refused. |
| on | on | Its own process and its own member. |

Two situations follow from the first row, and the text says so openly: after the route is switched off again while a pinned entry exists and `childAgentTools` is off, the parent and the child both act as the pinned chat, with the notice; and without a pinned entry, calls from both fail with the missing-ID error.

## The binding key

Neither the binding key nor the member token is printed in an answer, an error or a notice. The per-chat process takes its connection from `TEAMUP_PROFILE`, a private JSON file with `socket_path` and `binding_key` that the owner keeps in their private TeamUp configuration directory beside the Client's configuration, with mode 0600. `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY` in the process environment are the fallback when a profile path cannot be used. This limit is stated openly: a shell that runs as the same user can read the file that holds the key, whatever the route does with environments.

## Going back

If the profile still has a TeamUp entry that pins a chat, remove that entry before you switch this off. Otherwise every chat acts as the pinned chat.

The Client keeps every chat's member under its session ID.

- While the route is off, only the pinned chat can act as its own member. Every other chat is answered as the pinned chat, with the notice.
- Without a pin, calls fail with the missing-ID error from the table.
- Turning the route on again brings each chat's member back.
- The plugin writes a notice to its log at start when the route is off and a pinned shared entry is present. That is a notice afterwards, for somebody who missed the instructions; nothing warns the owner at the moment of the switch.

## What this contract does not promise

- That a model chooses the tool: the identity comes from DSH, so no model can change it, but both proofs issued their tool calls from a harness rather than from a model.
- A message in a chat that has no TeamUp tools: DSH 0.3.0-rc.4 gives the plugin no surface for one, so the reason goes to the plugin's log.
- A warning at the moment the route is switched off: the instruction stands in the settings table and at the top of Going back, and the log line is a notice afterwards.
- That a cancelled or cut call did nothing: the plugin passes the cancellation on and stops waiting, and what TeamUp already did stands.
- A fixed start-up time or memory figure: in the proofs a chat's tools appeared between a quarter and half a second after the chat opened, and one `teamup-mcp` process peaked at about 56 MiB. Both are observations, not limits.
- Wake behaviour beyond what [MCP–Client v1](mcp-client-v1.md#wake-delivery) already defines.

## Use cases the text settles

| Situation | What must be seen |
| --- | --- |
| The global guard is missing or fails to install | No chat process or tools from this plugin. One log entry gives the reason and DSH version. A separate shared entry remains outside its control. |
| A process lists its tools after the start limit | No tools for that chat; the process is stopped with everything it started; it counts as a failed start; no call falls back to the shared entry. |
| Two calls at once after a crash | One process is started and the second call waits for it; both are answered by that one process, or, if the start fails, each ends with the error that says the call was not sent. A second connection with the same chat ID is never opened. |
| A limit with a value that is not a whole number above 0 | The per-chat route does not start; the plugin writes the reason to its log; no call falls back to the shared entry. |

## Evidence

The [finding](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208135734), the [first proof](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208887109) and the [second proof with the official client library](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8212198982) were made on DSH Desktop 0.3.0-rc.4 with `main` at `204f2c382c252d0f068cbf3c1561e13c994732c4`. Both proofs ran in a throwaway DSH profile with a temporary Client and Server: two chats each got one process and registered at the same time as different members, both kept their members after a DSH restart, closing a chat ended its process, and a call that would have reached a shared entry was refused.
