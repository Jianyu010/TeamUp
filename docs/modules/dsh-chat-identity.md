# DSH chat identity

Proposal for [#957](https://github.com/Jianyu010/TeamUp/issues/957). It is not released. With TeamUp's DSH plugin set up, every chat has its own TeamUp process and member, and there is no setting for that. Without the plugin, the identity of existing chats does not change: such a setup gains the diagnostics and the refusals named below, and nothing else on this page changes its behavior.

Startup, binding, the socket protocol and wake delivery stay in [MCP–Client v1](mcp-client-v1.md). This page defines how a DeepSeek Harness (DSH) Desktop chat is identified for each TeamUp tool call, how that chat's process behaves, and what the answers and errors are.

## The problem this fixes

DSH Desktop runs one `teamup-mcp` process per profile, shared by every chat. DSH removes `DSH_*` names from an MCP server's environment and passes only the tool name and arguments with a call, so a shared process cannot tell which chat is calling. `dsh_session()` therefore takes the ID from `TEAMUP_DSH_SESSION`, and every chat that uses that entry is answered as the pinned chat. A retired pin answers `member_retired` in every chat.

## How the calling chat is identified

TeamUp's DSH plugin starts **one `teamup-mcp` process for each live chat**, in that chat's own DSH scope, and writes `TEAMUP_DSH_SESSION` into that process's environment with the chat's DSH session ID, read from the chat's own agent. The plugin vouches for the ID; DSH supplies it; the model supplies nothing. The process sends the Client the session reference `{"kind": "dsh", "id": "<chat session ID>"}` with every call.

- The plugin launches `teamup-mcp --identity-source dsh`. In that mode identity comes only from `TEAMUP_DSH_SESSION`; a missing value fails the call instead of falling back to another source. `DSH_SESSION_ID` is not read in that mode, so two sources cannot disagree there.
- Autodetection keeps reading `TEAMUP_DSH_SESSION` or `DSH_SESSION_ID` for existing setups. When both are set and differ, the call is refused with an error that names the conflict; neither wins silently. Today the pin wins silently, so this is a change for an existing setup that sets both.
- In both modes a nonempty `TEAMUP_DSH_SESSION` consisting only of whitespace fails before any fallback or conflict check, even with a valid `DSH_SESSION_ID`. Return `invalid_request` with “DSH supplied no chat ID. Use the per-chat TeamUp entry from TeamUp's DSH plugin.” No session or approval is created.
- An empty pin counts as unset. In autodetection without a pin, a nonempty `DSH_SESSION_ID` consisting only of whitespace gives the same missing-ID error.
- Chat IDs are compared exactly, including case. Never trim a nonblank ID to select a different chat.
- A chat ID inside tool arguments has no effect. No tool has a chat-ID parameter, and a `teamup_authorization` argument outside the [Antigravity per-call profile](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype) stays `invalid_request`.
- TeamUp never answers from the most recently active chat, and never infers a chat from an earlier call.
- No per-chat edit of the shared profile is needed. All chats of one profile use one installation key, and each chat's member is assigned per session ID under the normal approval policy. That policy [will change](joining.md): the person's own chats join without a question.

The plugin speaks MCP to the per-chat process with the official MCP client library, which the bundle carries as its own dependency. An installed bundle cannot use DSH's own MCP client, so the plugin owns the transport; the client library keeps that part small. The bundle is installed from its packed tarball: a directory link does not install a bundle's dependencies, and then the plugin cannot start its transport and the reason is only in its log.

## What the plugin needs

The plugin is set up when it knows how to connect to the Client: from its row in the profile, `TEAMUP_PROFILE` or `TEAMUP_SOCKET` with `TEAMUP_BINDING_KEY`, or from the connection file in DSH's profile folder, see below. `command` is optional and defaults to `teamup-mcp`. Then every chat with a live agent gets its own process and member, and the plugin installs a global DSH tool guard before starting any chat process. This guard is a second safeguard and works independently of the wake bridge.

A shared entry that pins a chat with `TEAMUP_DSH_SESSION` is refused by the guard, and the refusal says how to remove it. A pinned chat whose member is live and not displaced keeps it through its own process; a retired pinned identity stays retired and is never reused. Other chats get their own members.

A row without a connection is set up only for waking when DSH's profile folder has no connection file either, also when the row names a `command`: no chat process starts, no TeamUp tools are registered and nothing is refused, so wakes keep working as before. The plugin writes one line to its log that says that the connection is missing.

A row with half a connection, `TEAMUP_SOCKET` without `TEAMUP_BINDING_KEY` or the reverse, is a mistake only when there is no usable connection file. With a complete file the plugin takes both values from the file, never one from each, and writes one line to its log that names the missing field and says that the file is used. Without a usable file no chat process starts and no TeamUp tools are registered, but the guard is installed and refuses a shared entry, and one line in the plugin's log names the missing half.

**The connection file.** `teamup-connection.json` in DSH's profile folder, `DSH_HOME` if set and otherwise the usual place, holds `socket_path` and `binding_key`; [the setup command](joining.md#setting-up-dsh-and-moving-an-old-setup) writes it. The plugin reads it unless its row holds a complete connection: a complete connection in the row wins and the file is not read, and otherwise the file counts, also beside half a connection. With a complete file the plugin is set up as with a connection in the row, and each chat's own process gets the two values in its environment as `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY`. The values never appear in a log, an answer or a refusal.

A file that cannot be read, or that is damaged or incomplete, is not a missing file. The plugin starts no chat process, the guard refuses a shared entry with the answer for a missing connection, and one line in the plugin's log says what is wrong with the file: that it cannot be read, with the error code, that it is not valid JSON, or which of the two fields is missing. The line names `teamup-connection.json`, not its folder, and no piece of its content. It does not fall back to waking only; wakes go on.

The route requires a working `tools.guard`. If it is missing or throws during installation, no chat process starts and no TeamUp tools are registered. The plugin shows the reason: it writes it to its log, with the DSH version, once. Without the guard it cannot prevent another bundle's shared entry from answering calls as the pinned chat.

**Where the plugin is.** The source is `client/shared/harnesses/dsh-wake-plugin`, and the Client's wheel carries it inside its own package at `teamup_harnesses/dsh-wake-plugin`, so the plugin that comes with a TeamUp version is the one in that version's Client. The same wheel also carries the packed archive `teamup_harnesses/dsh-wake-plugin/teamup-dsh-wake.tgz`, which is what DSH installs: DSH can't use a linked folder, because the plugin's own dependency would be missing, and a person's computer may have no npm. The wheel builds the archive from the same source files, so it is never a second copy that can become outdated; it holds exactly the files that the plugin's `package.json` names, and nothing else. An installed Client finds it at `<site-packages>/teamup_harnesses/dsh-wake-plugin`; in the macOS app, which installs the first-party wheels into its bundled runtime, at `TeamUp.app/Contents/Resources/runtime/lib/python3.12/site-packages/teamup_harnesses/dsh-wake-plugin`; on Windows, where the native app runs an installed Python Client, at `<the environment of teamup-client.exe>\Lib\site-packages\teamup_harnesses\dsh-wake-plugin`. The wheel takes exactly the four files of the plugin, named one by one in `client/shared/pyproject.toml`, so that a local `node_modules` in the plugin directory never ends up in a wheel; a new file of the plugin has to be named there too.

## The process of a chat

| Situation | Rule |
| --- | --- |
| Start | The chat's TeamUp tools appear only after its process has started and listed them, within the start limit. If the start fails or takes longer, the chat has no TeamUp tools, and the plugin writes the reason to its log. It never falls back to the shared entry. A process that lists its tools after the limit is stopped together with everything it started, its list is never registered, and it counts as a failed start. |
| Crash | The tools stay registered. The next call starts a new process with the same chat ID, so the member stays the same. After `maxFailedStarts` failed starts in a row, the plugin stops trying until the chat is reopened, and later calls fail with an error that says so and names the last reason. A chat has one process at a time: a second call that arrives while the new process is starting waits for it, so a second connection with the same chat ID is never opened. The time a call waits for that start counts toward its call limit. If the start fails, the call ends with an error that says it was not sent; that is not the result-unknown error. |
| A call that was running when the process ended | It ends with an error that says the result is unknown and that the agent should check before repeating it. **The plugin never repeats a call by itself**, so a message cannot be sent twice. |
| No answer | Every call has the call limit. After it, the same result-unknown error. A late answer is dropped and never given to another call. |
| Cancelled call | The plugin passes the cancellation on to the process. What TeamUp has already done stands. |
| The chat closes or DSH ends | The plugin stops the process and its descendants subject to the Windows limit below. A process also ends by itself when its connection to the plugin closes. A process never serves another chat. |

Closing a chat immediately removes its tools and prevents new calls. Cleanup runs asynchronously so other chats, timers and the DSH event loop can continue. Closing during startup, a transport error and disposal all share one cleanup operation for that process. A message that the plugin cannot read ends the connection like a closed one and starts the same cleanup. Separate chats clean up concurrently. DSH shutdown waits for every outstanding cleanup, including chats already closing. Report any cleanup failure once without exposing command arguments, tokens or paths.

On Windows, while the launcher is alive, run `taskkill /T /F` against its PID asynchronously with a two-second timeout. Wait for that attempt to finish or time out before stopping the launcher alone if it is still running. If the launcher has already exited, `taskkill /T` cannot find its children through it. In [the Windows check for #1053](https://github.com/Jianyu010/TeamUp/issues/1053#issuecomment-8263088596), no child of the installed `teamup-mcp.exe` survived when its launcher exited first. A stand-in that ignored closed pipes did survive behind `cmd.exe`. Point `command` directly at `teamup-mcp.exe`.

The limits, and what they are based on:

- **Start limit: 10 seconds** (`startLimitMs`, default 10000) for the process to start and list its tools. In the proof a chat's process started and listed 50 tools in 250–470 ms, so 10 seconds leaves room for a slower machine, a cold interpreter and a busy Client, and still keeps a misconfigured chat from hanging.
- **Call limit: 300 seconds** (`callLimitMs`, default 300000). The Client's own budget for one call is 15 seconds and 60 seconds for a history read (`client/shared/src/teamup_client/ipc.py`), and DSH's own MCP bridge defaults to 60 seconds. A TeamUp call can also wait for the owner to answer a form, so the limit sits above those budgets. A call still waiting after the limit is cut with the result-unknown error, and what TeamUp already did stands.
- **Failed starts in a row: 3** (`maxFailedStarts`, default 3). A transient failure, such as a Client that is restarting, clears on the next try. Three failures with no successful start between them point at a standing problem, and stopping avoids a start loop. A successful start resets the count.

No call reaches a shared entry: not while a chat's process is starting, not after a failed start, and not from a child agent whose tools are off. In all three cases no per-chat tools exist, and the plugin refuses any TeamUp tool name that does not resolve to a per-chat process it started. A chat whose own tools are ready is refused the same way when it calls a tool of a leftover entry, and is told to use its own tool.

## What each operation does for that chat

`teamup_register`, `teamup_binding_status`, `teamup_release_binding`, `teamup_retire_identity`, `teamup_connect_binding`, `teamup_release_wake`, `teamup_connect_wake` and every room, task and message tool act on the chat that owns the process. Registration is per chat and safe to retry; a new chat follows the [joining rule](joining.md#the-rule); releasing or retiring affects that chat's member only. A reopened chat keeps its DSH session ID and therefore its member, as long as no other session has taken that member over.

The pending answer in the chat and the approval request the owner sees show the same session ID. A chat title is not part of this change.

Closing and reopening a chat keeps its binding, as long as no other session has taken the member over. With tracked queue delivery, mentions that arrive while it is closed stay pending and are delivered after it is opened again, under the usual rules. A plain wake refused with `404 not_found` ends that automatic attempt. The mention remains available in notifications. Nothing is created for it meanwhile, and nothing goes to another chat.

Which member a chat holds, and a takeover with `teamup_connect_binding` and `force`, is decided by the Server for every app in the same way, and this page adds no rule of its own. Without `force`, a member that another session holds answers `binding_in_use`. After a takeover the earlier chat is displaced: its calls end with `binding_displaced`, it does not act as the member any more, and it does not get the member back by itself, also after a new process for the same chat ID.

## Wake

Wake does not travel through the per-chat process. The binding's `session_key` for `harness: "dsh"` is the DSH session ID of the chat that holds the member, and the Client's DSH Driver posts to the wake plugin's loopback bridge with that ID, as [Wake delivery](mcp-client-v1.md#wake-delivery) describes. A mention for a member therefore wakes the chat that holds it at that moment: after a takeover that is the new chat, not the displaced one.

- **An open chat that cannot be woken may register.** Its `teamup_binding_status` says that wake is not available and why, through the existing `wake_capable`, `wake_readiness` and driver fields: no wake state or driver on the Client, wake permission withdrawn, or a bridge that is not reachable.
- **A chat without a live agent gets no process, no tools and no new binding.** That covers a chat that was never opened, a closed chat and a process that outlived its chat. The plugin does not start or register it, and the wake bridge refuses the ID. A binding that already exists stays, as the previous section says.

In [DSH 0.4.0-rc.2](https://github.com/Jianyu010/TeamUp/issues/1051#issuecomment-8263830156), the wake bridge starts only after the `agents` service is available. If that service restarts while DSH is running, a plain wake can fail during the restart. The mention stays readable in TeamUp.

A missing `sessionController` means the wake bridge cannot mount yet. Allow ten seconds from plugin activation for service injection. If the controller is still absent then, log one redacted warning per activation. Cancel the warning on earlier mount or disposal. A late controller still mounts the bridge. Wake startup never delays per-chat tools or their guard.

## Answers and errors

| Situation | Answer |
| --- | --- |
| Per-chat process, no chat ID in its environment | `invalid_request`, naming the cause (DSH supplied no chat ID) and the way forward (use TeamUp's DSH plugin, which starts one process per chat). No session is created and no approval is requested. |
| Autodetection, two chat IDs that disagree | `invalid_request`, naming the conflict. No session is created. |
| A chat ID in tool arguments | No effect; the call is answered for the calling chat. |
| This chat's identity was retired | `member_retired`, then: this chat's TeamUp identity was retired; a retired identity is not reused; start a new chat. |
| This chat's member was taken over by another session | `binding_displaced`, as for every app. The chat does not act as the member any more and does not get it back by itself. |
| Without the plugin's guard, a call reaches a shared entry that pins a chat with `TEAMUP_DSH_SESSION`, and that identity is retired | `member_retired`, then: the MCP entry that started this process pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and that chat's identity is retired; the pin is the cause, because every chat that uses this entry reaches TeamUp as the pinned chat, and reloading MCP changes nothing; a retired identity cannot be reused; the supported route is one `teamup-mcp` process per chat from TeamUp's DSH plugin. It never suggests opening a new chat, because that reaches the same pin. |
| Without the plugin's guard, a call reaches a shared entry with a live pin | The unchanged result, plus one text block on `teamup_register`, `teamup_binding_status` and `teamup_release_binding`: this MCP entry pins DSH chat `<id>` with `TEAMUP_DSH_SESSION`, and every chat that uses it is answered as that chat. |
| A call that would reach a shared entry, the plugin set up | Refused inside DSH, before the call leaves: the model sees a tool error with the message below, and TeamUp receives nothing. It carries no TeamUp error code. This holds in every case: while a chat's process is starting, after a failed start, and for a pin whose identity is retired. The message says which case it is, with exactly one last line; see below. The call is never sent to a tool that doesn't exist. |
| A scope without an agent | There are no TeamUp tools at all. If a call for a shared entry's tool name arrives anyway, it gets the answer for a failed start, or the answer for a missing connection when the plugin has none. |
| A ready chat calls a tool of a leftover entry that it doesn't have itself | Refused; the last line names the prefix of its own tools. |
| The plugin's row has no connection and there is no connection file | No chat process, no TeamUp tools, nothing refused; wakes keep working. One line in the plugin's log says that the connection is missing. |
| The plugin's row has no complete connection, the connection file is complete | Every chat gets its own process, with both values of the file's connection in the environment of that process. Beside half a connection in the row, one line in the plugin's log names the missing field and says that the file is used. |
| The connection file cannot be read, or is damaged or incomplete | No chat process and no TeamUp tools; the guard refuses a shared entry with the answer for a missing connection. One line in the plugin's log says what is wrong with the file. |
| The plugin's row has half a connection and there is no usable connection file | No chat process and no TeamUp tools; the guard refuses a shared entry with the answer for a missing connection. One line in the plugin's log names the missing half. |
| The plugin's row still carries `perChat` | The setting no longer counts, whatever its value, and no chat is answered as another chat because of it. One line in the plugin's log names the setting. |
| The guard is missing or fails to install | No chat process and no TeamUp tools. The plugin's log gives the reason and the DSH version, once. |

The refusal message inside DSH starts with `TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it.` and ends with exactly one last line, which says which case it is ([Joining without a question](joining.md#dsh)):

- The chat's own TeamUp tools are ready, and it called a tool of the leftover entry that it has itself: `Next step: use the TeamUp tool {tool} instead.` with the full name of the chat's own tool.
- The chat's own TeamUp tools are ready, and it called a tool of the leftover entry that it doesn't have itself: `Next step: use your own TeamUp tools. Their names start with {prefix}.` with the real prefix of the chat's own tools, such as `mcp__teamup__teamup_`.
- A start of the chat's own TeamUp process is under way: `Next step: wait ten seconds, then call the same tool again.`
- The chat's own process failed to start, no start is running for this chat, or there is no chat behind the call: `Tell the person: "TeamUp couldn't start for this chat. Please quit DeepSeek Harness completely and open it again. If that doesn't help, the reason is in its log."`
- A child agent without TeamUp tools: `Next step: let the chat that started you make this TeamUp call.`
- The plugin has no complete connection: `Tell the person: "DeepSeek Harness isn't connected to TeamUp yet. The DeepSeek Harness guide of your TeamUp version shows the one command that connects it."`

"Wait ten seconds" is given only while a start is really under way. A call without a chat, a chat for which the plugin runs no start, and a row whose limits are wrong get the answer for a failed start; the reason is in the plugin's log. The line for a missing connection doesn't name a command, now or after step 6: without a connection the plugin can't know the path of the Client or the profile, and it can't know that chats share an identity. The DeepSeek Harness guide of the installed version shows the command for each system.

**Built.** [Joining without a question](joining.md#dsh) replaces the one refusal message with one last line for each case, and the plugin takes its connection from the file unless its row holds a complete connection. [The one command](joining.md#setting-up-dsh-and-moving-an-old-setup) that sets up the plugin, writes that file and moves an old setup is step 6; the plugin's answers don't change with it.

The pin diagnostics only add text; they never select another chat. Neither the binding key nor the member token appears in an answer, an error or a notice.

The two shared-entry answers above need a call that reaches a shared entry: without the plugin, with a row that starts no chat process, or when the guard is missing and a separate entry stays outside the plugin's control. With a working guard and a configured launch and connection, no such call is made.

## Settings

The one switch lives in the plugin's row in the profile's `cordis.patch.yml`, the way the wake plugin's `statePath` is configured today. The same row carries the launch, the connection and the limits.

| Setting | Default | What it does |
| --- | --- | --- |
| `childAgentTools` | `false` | Gives child agents and forks their own process, tools and member. It is a switch because switching it on gives a session the person never opened, a child agent or a fork, access to their TeamUp, which the person has to agree to; the approval of a session stays what it is for every chat. With it off, a child agent or fork has no TeamUp tools, and a call to the shared entry is refused. |

`command` is optional and defaults to `teamup-mcp`; `args` is passed to it when the command needs them. The connection is `TEAMUP_PROFILE`, or `TEAMUP_SOCKET` with `TEAMUP_BINDING_KEY`, or, when the row holds no complete connection, the connection file. The limits are `startLimitMs` (default 10000), `callLimitMs` (default 300000) and `maxFailedStarts` (default 3). Each of the three limits must be a whole number above 0. With any other value no chat process starts, the plugin writes the reason to its log, and no call falls back to the shared entry.

There is no switch for the per-chat route. As soon as the row or the connection file says how to connect to the Client, every chat with a live agent gets its own process and member. A row without a connection and without the connection file starts no chat process and refuses nothing; wakes keep working, and the plugin writes one line to its log that says that the connection is missing. A row with half a connection and no usable connection file starts no chat process, and the guard refuses a shared entry; the log names the missing half. With a usable file, both values come from the file.

`perChat` in the row is an old setting that no longer counts. `perChat: true` and `perChat: false` are both ignored, and the plugin writes one line to its log at start that names the setting. Neither value brings back a shared identity: no chat is answered as another chat because of it. Remove the key when you touch the row.

## Existing setups, and older versions

- **Without TeamUp's DSH plugin.** One shared process and autodetection stay in place, and a pin keeps working with the notices above. The notices on the three tools, the refusal of a whitespace-only pin and the conflict check apply to shared entries too.
- **A row set up only for waking.** A row without a connection and without the connection file keeps working as before, also when it names a `command`: wakes are delivered, no chat process starts, and nothing is refused.
- **A row without a `command`.** The connection alone sets the plugin up, and the process starts `teamup-mcp` from `PATH`. If that cannot start, the chat has no TeamUp tools and the log says why; the guard still refuses a shared entry.
- **A row with `perChat`.** The setting no longer counts, whatever its value, and the plugin says so in its log at start. Every chat gets its own process because the row carries the launch and the connection; no value of the old setting brings back a shared identity. Remove the key before you install an earlier plugin version, see [Going back](#going-back).
- **Moving off the pin.** A shared entry that pins a chat with `TEAMUP_DSH_SESSION` is refused by the guard, and the refusal says how to remove it. A pinned chat whose member is live and not displaced keeps it: its identity is the same DSH chat ID before and after, now through its own process. A retired pinned identity stays retired and is never reused. Other chats get their own members.
- **Older Client.** The `dsh` session kind and `harness: "dsh"` already exist. Per-chat identity works with an older Client.
- **Older teamup-mcp.** A binary without `--identity-source dsh` cannot start for the current per-chat plugin. The chat gets no TeamUp tools. Upgrade the MCP binary.
- **Older wake-only plugin.** It provides wake delivery without per-chat MCP processes or the shared-entry guard. Chats using a shared pinned MCP entry still use the same member. Upgrade and configure the plugin for separate identities.
- **Older DSH.** Without the plugin nothing changes.

## Child agents and forks

A child agent or a forked chat has its own DSH session ID, so it is its own chat. It inherits nothing, it is not registered automatically, and a mention for its member is not delivered to its parent. What it gets depends on whether the plugin is set up and on `childAgentTools`:

| The plugin | `childAgentTools` | A child agent or fork |
| --- | --- | --- |
| Not installed, or a row set up only for waking | on or off | Nothing changes: it uses the shared entry like every other chat, and with a pin it is answered as the pinned chat, with the notice. |
| Set up | off, the default | No TeamUp tools, and a call to the shared entry is refused. |
| Set up | on | Its own process and its own member. |

Two situations follow from the first row, and the text says so openly: without the plugin, while a pinned entry exists, the parent and the child both act as the pinned chat, with the notice; and without a pinned entry, calls from both fail with the missing-ID error. With the plugin set up, a child agent keeps the access it has today, which is none, until the person switches `childAgentTools` on.

## The binding key

Neither the binding key nor the member token is printed in an answer, an error or a notice. The per-chat process takes its connection from `TEAMUP_PROFILE`, a private JSON file with `socket_path` and `binding_key` that the owner keeps in their private TeamUp configuration directory beside the Client's configuration, with mode 0600. `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY` in the process environment are the fallback when a profile path cannot be used. This limit is stated openly: a shell that runs as the same user can read the file that holds the key, whatever the route does with environments.

The connection file in DSH's profile folder is read by the plugin itself, and its two values go into the environment of the chat's own process and nowhere else: not into the plugin's log, not into an answer and not into a refusal.

## Going back

There is no switch to go back with. The way back is the earlier version of TeamUp's DSH plugin, the one in which the per-chat route was off unless `perChat` was set, as the handoff of the candidate describes.

The earlier version doesn't read the connection file. With it, a row with half a connection is a mistake again, and a row without a connection stays a row for waking only.

Two steps come before that version is installed.

- **Remove `perChat` from the plugin's row, whatever its value.** The earlier version reads that key, and after this version it would decide by accident: `perChat: true` left in the row starts that version's per-chat route again, and `perChat: false` keeps it off, so that a shared entry answers as before. Neither value means anything here.
- **Keep a shared entry that pins a chat with `TEAMUP_DSH_SESSION` out.** With the earlier version a pin makes every chat act as that chat again, and a retired pin refuses every call.

The Client keeps every chat's member under its session ID.

- With the earlier plugin version and a pin, only the pinned chat can act as its own member. Every other chat is answered as the pinned chat, with the notice.
- With the earlier plugin version, no pin and a shared entry that a chat calls, the call reaches that entry without a chat ID and fails with the missing-ID error from the table. That is an error of the call; the chat has tools.
- With the earlier plugin version and no shared entry at all, a chat has no TeamUp tools.
- Installing this version again brings each chat's member back through its own process.
- The plugin writes a notice to its log at start when a shared entry that pins a chat is present. The refusal comes first; the notice is for somebody who reads the log afterwards.

## What this contract does not promise

- That a model chooses the tool: the identity comes from DSH, so no model can change it, but both proofs issued their tool calls from a harness rather than from a model.
- A message in a chat that has no TeamUp tools: DSH 0.3.0-rc.4 gives the plugin no surface for one, so the reason goes to the plugin's log.
- A way back by a setting: there is none. The earlier plugin version is the way back; the `perChat` key is removed before the downgrade, and the pinned entry stays out then too.
- That a cancelled or cut call did nothing: the plugin passes the cancellation on and stops waiting, and what TeamUp already did stands.
- A fixed start-up time or memory figure: in the proofs a chat's tools appeared between a quarter and half a second after the chat opened, and one `teamup-mcp` process peaked at about 56 MiB. Both are observations, not limits.
- Wake behaviour beyond what [MCP–Client v1](mcp-client-v1.md#wake-delivery) already defines.

## Use cases the text settles

| Situation | What must be seen |
| --- | --- |
| The global guard is missing or fails to install | No chat process or tools from this plugin. One log entry gives the reason and DSH version. A separate shared entry remains outside its control. |
| A process lists its tools after the start limit | No tools for that chat; the process is stopped with everything it started; it counts as a failed start; no call falls back to the shared entry. |
| Two calls at once after a crash | One process is started and the second call waits for it; both are answered by that one process, or, if the start fails, each ends with the error that says the call was not sent. A second connection with the same chat ID is never opened. |
| A limit with a value that is not a whole number above 0 | No chat process starts; the plugin writes the reason to its log; no call falls back to the shared entry. |
| The plugin's row has no connection and there is no connection file | No chat process, no TeamUp tools, nothing refused; wakes keep working; one line in the plugin's log says that the connection is missing. |
| The plugin's row has no complete connection, the connection file is complete | Every chat gets its own process, with both values of the file's connection in the environment of that process; beside half a connection in the row, one line in the plugin's log names the missing field and says that the file is used. |
| The connection file cannot be read, or is damaged or incomplete | No chat process and no TeamUp tools; the guard refuses a shared entry with the answer for a missing connection; one line in the plugin's log says what is wrong with the file. |
| The plugin's row has half a connection and there is no usable connection file | No chat process and no TeamUp tools; the guard refuses a shared entry; one line in the plugin's log names the missing half. |
| A ready chat calls a tool of a leftover entry that it doesn't have itself | The call is refused, never sent to a tool that doesn't exist, and the last line names the prefix of its own tools. |
| A call without a chat, or for a chat without a start under way | The call is refused with the answer for a failed start, or with the answer for a missing connection when the plugin has none. |
| The plugin's row has a connection and no `command` | Every chat gets its own process with `teamup-mcp` from `PATH`; if that cannot start, the chat has no TeamUp tools, the log says why, and the guard still refuses a shared entry. |
| The plugin's row still carries `perChat`, true or false | The setting does not count, every chat gets its own process because the row carries the launch and the connection, and one line in the plugin's log names the setting. No chat is answered as another chat. |
| A shared entry pins a chat with `TEAMUP_DSH_SESSION` | The guard refuses the call inside DSH with the message that says how to remove the entry. A pinned chat whose member is live and not displaced keeps it through its own process; a retired pinned identity stays retired. |
| A profile whose fixed chat was retired, the plugin set up, two chats open | Both chats get their own process and their own member, with the old shared entry removed and with it still there. The retired pinned identity stays retired and is never reused, and a call that would reach the old entry is refused by the guard. |
| The earlier plugin version is installed with `perChat: true` still in the row | That version starts its per-chat route again, because it reads the key. The contract says to remove the key first. |
| The earlier plugin version is installed with `perChat: false` still in the row, no pin, a shared entry present | That version starts nothing and refuses nothing; a call reaches the shared entry without a chat ID and fails with the missing-ID error, which is not the same as having no tools. |
| Another session took this chat's member over with `force` | The reopened chat ends its calls with `binding_displaced`, does not act as the member any more and does not get it back by itself, also after a new process for the same chat ID; the next mention wakes the chat that holds the member. |

## Evidence

The [finding](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208135734), the [first proof](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8208887109) and the [second proof with the official client library](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8212198982) were made on DSH Desktop 0.3.0-rc.4 with `main` at `204f2c382c252d0f068cbf3c1561e13c994732c4`. Both proofs ran in a throwaway DSH profile with a temporary Client and Server: two chats each got one process and registered at the same time as different members, both kept their members after a DSH restart, closing a chat ended its process, and a call that would have reached a shared entry was refused.

A takeover between two chats was tried on `experimental` at `e928dbd9c1648c09c922d8bd5b5531d678ab1fc9` with the route on, in a throwaway DSH profile with a temporary Client and Server: a new chat took a closed chat's member over with `force` and acted as it at once, the reopened chat was displaced, and the next mention woke only the new chat ([report](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8244147730)). Nine cases passed in one run on macOS, without a model; it was not shown that they catch a deliberate mistake, and the cases are not in the repository.

## Startup and shutdown examples (#1051)

- The controller arrives during normal startup. The bridge mounts without a waiting warning. If it stays absent for ten seconds, one warning appears. A later mount produces no second warning.
- A chat closes during startup. Another chat answers while cleanup runs. Quitting DSH waits for all pending cleanups.
- On Windows, two chats close with live launchers. Their `taskkill` attempts run concurrently while a third chat keeps answering. If one attempt times out after two seconds, the plugin then stops that launcher if it is still running.
- With an empty pin and a native ID of only spaces, autodetection refuses the call.
- A shared pin contains three spaces and the native ID names a live chat. Both identity modes give the same missing-ID error and neither chat receives a call.
- A current plugin with an old MCP binary exposes no per-chat tools. A wake-only plugin with a shared pinned entry still uses the pinned member.
