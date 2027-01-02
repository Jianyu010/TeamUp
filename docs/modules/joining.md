# Joining without a question, and one next step in every answer (#983, #957)

**Status:** contract for [#983](https://github.com/Jianyu010/TeamUp/issues/983) and [#957](https://github.com/Jianyu010/TeamUp/issues/957). Steps 1 through 3 are implemented. They cover Client admission and the local session list, **Remove** and **New** in Workspace, and the next steps that the Client and `teamup-mcp` give in their answers. Later steps describe planned behavior.

The requirements come from the repository owner: [joining without a command](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8284540254) and [answers that lead a weaker model on](https://github.com/Jianyu010/TeamUp/issues/957#issuecomment-8284565445). What the approval protects today is listed case by case [on #983](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8284720479).

## The rule

A person who is signed in on their own device opens a new chat, and the chat can join TeamUp. So can a session that another session of the same account has started. Nobody runs a command or clicks for it. This is the normal behavior, and no setting turns it on or off.

The Client lets a session in by itself when all of these hold:

1. The request comes through the Client's private local socket with the key of an ordinary installation from `installs`.
2. The Client has an account sign-in: a signed-in TeamUp app, or a saved `account_token`.
3. The installation isn't set up for background workers and never was.
4. Nobody has decided on this session yet: the Client has no record of it, or it is still waiting.

**When.** With the session's first call other than `attach`. The Client records it as `approved` in one local transaction and then handles the call. The Client records the admission time in the same transaction.

**Joining and membership are two things.** A session that was let in isn't a member yet. It becomes one when the agent calls `teamup_register`, takes over an existing member with `teamup_connect_binding`, or when the [registration hook](mcp-client-v1.md#workspace-opt-in-for-lifecycle-registration) that the person set up does it. Any other call that needs a member is answered with that next step.

**Worker installations.** Condition 3 reads the Client's own memory of installations that had workers, and the current policy. A worker journal that can't be read doesn't stop ordinary chats: the key of a worker installation never leaves the Client, and joining writes no [proof](member-origin.md#the-rules).

- If the Client's own memory or the current policy names the installation as a worker installation, the caller waits with `session_pending`, whether or not the worker journal can be read.
- If the Client cannot read its own memory of worker installations and the policy does not identify the installation as reserved, it records a new chat as pending and returns `session_pending` with the local approval command. The owner can approve it without a proof. Approved chats keep working. Once the memory is readable, an eligible waiting chat joins on its next call. A rejected chat stays out.
- If only the unreadable journal could show that, the caller joins like an ordinary chat, without a proof. As long as the history can't be read, a yes for the app gives it no proof either, and the Client sends [no kind](member-origin.md#the-rules).

The reason: an unreadable journal must not lock the person's ordinary chats out, and a session that joins this way gets no right to give orders.

**A decision always wins.** Letting a session in never replaces `rejected`, also when both happen at the same moment: the write applies only while the session has no record or is `pending`.

**What joining doesn't give.** No room, no invitation, no permission prompt of an app, no merging, no secret, and by itself [no right to give orders](#orders). Every room keeps its own rules. What does come along, as for every approved session today:

- The member is visible in the team directory and can join public rooms.
- Mentions in its rooms can wake it under the [wake default](mcp-client-v1.md#wake-delivery). It first has to join the room and confirm the Board. The person can switch the default off, for one session or for all.

### Who can and can't get in

| Who asks | What happens | What decides |
| --- | --- | --- |
| The person's new chat, or one that another of their sessions started | Joins | The rule above |
| Another user of the same computer | Never reaches the Client | The private socket and the check of the calling user. On native Windows, the private file with the port and its token |
| A caller with an unknown key | Refused | The installation key |
| A background worker that the supervisor started | Gets in as today, and the supervisor approves it | [Worker supervisor](managed-workers.md) |
| Any other session with the key of a worker installation | Waits with `session_pending` | Condition 3. An installation that ever had workers stays a worker installation |
| A session that was removed or rejected | Stays out | Condition 4 |
| A retired identity | Stays retired | The Client and the Server |
| Nobody is signed in | Refused, with the sentence about signing in. No session is recorded | Condition 2 |
| A profile that only has the old shared `enrollment_key` | Waits with `session_pending` | Condition 2. That key proves no person |
| A fixed binding from `bindings` | Works as today. It never needed an approval | [Session attachment](mcp-client-v1.md#session-attachment) |

**What the Client can't tell apart.** A program of the same computer user that can read the private files can act as one of the person's chats. This is so today as well: the same files hold the owner's key, and with it a program can approve itself ([#1008](https://github.com/Jianyu010/TeamUp/issues/1008)). One case gets weaker: a program that only has the installation key, for example inside a sandbox, waits today and will get in. The person sees it in the list and can remove it.

**The questions that remain.** Only the waiting cases in the table are left: the old shared key, and a stray session of a worker installation. For the old key, signing in once replaces the question for every later chat.

<a id="orders"></a>

## Do its messages count as orders?

**Only after the person says yes, once for each app.** Joining alone gives no such right. The repository owner [decided this on #983](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8285540479).

Two things have to be kept apart. One is whether a session may join and work. The other is whether its messages count as the owner's instructions for the owner's other sessions. Today a yes at the terminal answers both, because it also writes the [proof](member-origin.md#the-rules).

It matters for few messages. They only count if the person switched on [same-account orders](same-account-orders.md), which is off by default, and if the sender's app is on [the list](member-origin.md#the-rules). Today only Codex is on it. The yes for an app changes neither of the two.

- **Without a yes.** A session that joined by itself gets no proof. Its member has the kind `unknown`, and its messages are information. The person can still confirm single sessions with `teamup-client sessions origin`, as today.
- **The question.** The Client asks once for each ordinary installation whose app is on the list: "Should messages from your Codex chats on this computer count as your instructions to your other chats? This also covers chats you open later." It is asked in Workspace under **Settings → Sessions**, or with `teamup-client sessions orders <harness_instance_id> on`. An agent can't ask or answer it, and no answer means no.
- **The effect.** After a yes, a session of this installation that joined by itself sends the kind `normal` when it registers. A member that was registered before keeps its kind until the owner confirms it with `sessions origin`.
- **Never covered:** a background worker, a helper agent that is known to be one, a fixed or pinned binding, and a session that was removed. If a removed chat is brought back, the answer for the app doesn't cover it. The owner confirms that chat itself.
- **Taking it back.** One step, `teamup-client sessions orders <harness_instance_id> off` or the same switch in Workspace. From then on the Client puts the mark on no message of a session that relied on this answer. That holds at once and for all chats of the app. The kind on the Server stays, because it never changes, but without the mark no new message counts.
- **The limit.** A message that was sent with the mark before keeps it.
- **Storage.** A table of its own in the Client's store. An older Client doesn't know it, sends no kind for these sessions, and sets no mark it wouldn't set today.

## Helper agents

Some apps let a chat start helper agents. A helper isn't a chat the person opened, and shouldn't become a team member unnoticed. **A session with a chat of its own may join. A helper inside a chat may not, wherever the app tells TeamUp the difference.**

| App | What a helper does today | Afterwards |
| --- | --- | --- |
| DSH | Child agents and forks get no TeamUp tools, unless the person switched on [`childAgentTools`](dsh-chat-identity.md#settings) | The same for a helper. A fork the person opened, and a chat that another chat started as a chat of its own, should join like any chat. **Not known yet:** whether DSH tells these apart from a helper. Until the trial has shown it, nothing changes here |
| Claude Code | A helper inside a chat uses the chat's own TeamUp connection and its session ID, so it acts as that chat | The same. A separate session has its own ID and joins |
| Codex | A native helper has its own thread ID. The [source check](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8287874323) found a helper marker. | The adapter checks for `subagent_kind` in `_meta["x-codex-turn-metadata"]` regardless of its value. The Client refuses a new or pending helper before recording a session. Existing approvals and rejections stand. A missing field allows ordinary joining, including a fork the person opened. Unreadable metadata keeps its existing handling. The marker grants no rights. |
| Antigravity | A helper has a conversation ID of its own. **Not known yet:** whether a call says that it is a helper | Decided after the trial |
| ZCode, Kimi | **Not known yet** | Decided after the trial |

A trial uses the real app and is recorded on #983. If it shows that helpers of an app would join unnoticed, the case goes back to the Lab lead before that app gets the change.

For a new or pending session that the app identifies as a helper, its call is refused with `invalid_request` before a session is recorded. The next step it gets is: `Next step: let the chat that started you make this TeamUp call.`

## Seeing who joined, and removing a chat

**The list.** `teamup-client sessions` and **My sessions** in Workspace show every session that was let in. For one that joined by itself they add:

- that it joined by itself, and when;
- its app, and its member's name and responsibility once it has registered;
- its folder, if the registration hook reported one. Otherwise the list says that the folder isn't known. TeamUp doesn't receive chat titles today, so the list shows none.

If a chat joined by itself with no known folder, a later registration hook can fill in the folder once. A known folder stays unchanged. Rejected or removed chats and helpers get no folder from a later hook. This local update leaves the session state, admission time, decisions and proofs unchanged and makes no additional Server request.

For each row in `teamup-client sessions`, `joined_by_itself` is a Boolean, `joined_at` is the time of automatic admission in ISO 8601 with a time zone or null, and `folder` is the reported path or null. The existing `harness` identifies the app. The fields `member_name` and `member_description` are null until a member is registered. In `/api/workspace` each session has the same five fields and `new`, a Boolean that is false for every session that didn't join by itself. The page counts the number from `new`.

**New ones stand out.** Workspace puts sessions that joined since the person last opened **My sessions** at the top, marks them **New**, and shows their number beside the entry in the menu. Opening the list clears the number. There is no desktop alert for each chat. Today's alert, which asks for an approval, stays for the waiting cases only.

**My sessions** isn't a page of its own: it is always visible on the **Workspace** page. The list counts as opened when the Workspace page comes up in a visible window; a page that loads in a hidden window marks nothing until it becomes visible. A refresh of the open page isn't a new opening. The number stands beside **Workspace** in the menu, so it is seen from Team, Direct messages and a room. The **New** marks stay until the person leaves the page, so they can still be read after the number is gone.

A chat that joins while the list is open counts as new until the next opening: it goes to the top with **New**, and the number shows it. A new chat is always shown in My sessions, also without a member; its row has **Remove** like the others. The Client's list contains such a chat as joined, without a member. It must not look as if it had registered, and no other place that reads this list may take it for a member.

The page tells the Client with `POST /api/sessions/seen` and the body `{"sessions": [ID, ...]}`, the IDs of the new rows that the page really showed. Only those are marked. The route has the same checks as the other writes. It answers `{"state": "ready"}`, also if a session is gone by then. A body that isn't a list of strings gets the usual `400`, and nothing is marked. Unknown IDs are skipped.

**The native Windows app.** That app's page has IDs of its own, which belong to several Clients. It splits **seen** by Client and translates the IDs. If one Client doesn't answer, the others are marked all the same, and that one's chats stay **New**. **Remove** works there for a chat without a member too. An ID that belongs to no Client gets `404` for Remove and is skipped for seen.

**Where it's kept.** In a table of the Client's own, `session_admissions`: the session, the time, the folder if known, and whether the person has seen it. It stays on this computer. Neither the Server nor another member learns any of it, and no agent tool shows it.

**Removing a chat is one step.** In Workspace: **Remove** on its row, with one question that names the chat. On the command line: `teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID`. Both make today's owner decision `rejected`, with everything in [Session attachment](mcp-client-v1.md#session-attachment) under *Rejection*: the chat's access ends at once, and its member is released and stays available to the account.

- The Workspace route is `POST /api/sessions/remove?session=ID` with an empty body and the same checks as `/api/sessions/retire`. It answers `200` with exactly what `decide_session` returns. A session that has already been removed gets the same `200` again, not `404`: if the first answer is lost or the person clicks twice, the chat is out, and the page must not show a failure. A repeat is no new decision and doesn't interrupt a release that is under way; it makes no second release on the Server. While a release is still owed, the time in which the Client watches for a late enrollment starts again. That rule belongs to the owner of the state, not only to the route: at the terminal (`teamup-client sessions … reject`) it behaves as in Workspace. If nothing is owed any more, a repeat does nothing at all. Only a session that this Client doesn't know gets `404 not_found`. If the chat is removed but its member's release on the Server is still open (`server_release`), the page says that the chat is out. It doesn't show an error.
- **The order of the checks.** The usual origin and access checks come first; then a session that's already removed answers `200`; then the check of the expected member (`X-TeamUp-Expected-Member`), which stays as it is for a chat that isn't removed yet. Without a member, the page sends no expected member. In the native Windows app, which knows what its page was shown, a chat that has registered in the meantime gets the usual `409`, and the page shows the new state. A browser page never sends the header, so nothing is checked there: Remove removes the chat, as retire does today.
- **A removed chat doesn't come back by itself.** Registering again, a restart, an update or a sign-in don't change that. Only the person brings it back, with `sessions approve`.
- It is the chat that stays out, not the app. A new chat of the same app is a new session and joins. To keep a whole app out, remove its entry from `installs`.

## Updating and going back

| What is there | What happens |
| --- | --- |
| Approved sessions | Nothing. They keep their member, kind and wake settings |
| Waiting sessions of an ordinary installation | The update itself does nothing. Such a session joins with its own next call |
| Rejected sessions | They stay rejected |
| Sessions whose installation was removed from `installs` and came back | They are recorded as rejected, so the person brings each one back. New chats join |
| `auto_approve: true` | It no longer counts. It is the normal behavior now |
| `auto_approve: false`, or no value | It no longer counts. New chats join |
| `auto_approve` on a worker installation | As today: `true` is refused by the [worker policy](managed-workers.md), and sessions there never join by themselves |

- **Release note for this update.** When an ordinary installation has `auto_approve: false`, the Client writes one warning at each start: the setting no longer counts, new chats join by themselves, and how to remove one. The warning uses the literal placeholders in `teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID` and never includes a real path. The release notes say the same and name the command.
- **The key may stay in the file.** The Client doesn't remove it, because an older Client still reads it.
- **Going back to an older Client:** sessions that joined stay approved. New ones wait again, unless the file says `auto_approve: true`. Updating again lets the waiting ones in with their next call.
- **Older `teamup-mcp`, older Server:** the rule is in the Client alone. An older adapter passes on the Client's texts, and the Server isn't asked for anything new.
- **The registration hook:** chats in the folder that the person chose for it become members as soon as they start, without waiting for approval. The release notes say so.

## One next step in every answer

An agent that is stopped needs to know one thing: what to do now. A weaker model doesn't pick the right one from several pieces of advice.

**The form.** Every answer in the table below ends with exactly one line, and nothing follows it:

- `Next step: …` names one action that the agent can take itself, or
- `Tell the person: "…"` gives one or more plain sentences to pass on word for word. The agent then waits for the person and doesn't repeat the call.

**What holds for every line:**

- The error codes stay as they are. Only the text changes, and programs go on reading the code.
- It contains nothing the reader has to fill in. A command contains the full path of the `teamup-client` that belongs to the running Client, the full path of the profile, and the real IDs. It is quoted so that it runs as it stands in the usual shell of the system: `sh` on macOS and Linux, PowerShell on Windows.
- A caller whose key isn't known gets no path, installation or session ID.
- It never contains a key, a token or a password. Paths appear only in the answer to the agent on this computer, never in a log, on the Server or in a room.
- It never suggests taking over another identity or using `force`. Only the person decides that.
- The component that knows the cause writes the line: the Client for its own and the Server's refusals, `teamup-mcp` for its launch and for a Client it can't reach, and the DSH plugin for calls it refuses. None adds a second one.

In the table, `{client}`, `{profile}`, `{installation}` and `{chat}` stand for the real values. They never appear in an answer.

### The answers

| Case | Code | The last line |
| --- | --- | --- |
| The session was let in but isn't a member yet | `not_registered` | `Next step: call teamup_register.` |
| Nobody is signed in, or the sign-in has expired | `unauthorized` | `Tell the person: "Please open TeamUp and sign in. Then tell me to go on."` Without the app: `Tell the person: "Please stop the TeamUp Client on this computer, then run this and sign in: {client} login --config {profile}. Then start the Client again the way you started it before, and tell me to go on."` |
| The Client can't be reached | `unavailable` | `Tell the person: "I can't reach TeamUp on this computer. Please open TeamUp, and sign in if it asks. Then tell me to go on."` |
| The Client runs, but the Server can't be reached, on `teamup_register` | `unavailable` | `Next step: wait one minute, then call teamup_register again. Repeating it is safe.` |
| The same, and the Client knows that no attempt can succeed with this profile | `unavailable` | `Tell the person: "TeamUp can't reach its Server."`, followed by the reason the Client already gives |
| The key isn't known to this Client | `unauthorized` | `Tell the person: "The TeamUp entry in this app doesn't belong to the TeamUp that is running. Please set the entry up again with a key from the TeamUp profile on this computer, and restart this app."` |
| The person removed this chat | `unauthorized` | `Tell the person: "You removed this chat from TeamUp. To bring it back, run: {client} sessions --config {profile} approve {installation} {chat}"` |
| Waiting, with the old shared key | `session_pending` | `Tell the person: "To let this chat into TeamUp, run: {client} sessions --config {profile} approve {installation} {chat}"` |
| Waiting, with the key of a worker installation | `session_pending` | `Tell the person: "This app uses a TeamUp key that is reserved for background workers. Please give it the key of an ordinary installation."` |
| This chat's own identity was retired | `member_retired` | `Tell the person: "The TeamUp identity of this chat was retired for good. Please open a new chat and ask it to register in TeamUp. It gets an identity of its own."` |
| A chat tries to take over a member that was retired | `member_retired` | `Next step: call teamup_register. You get an identity of your own.` |
| A chat tries to take over a member that another session holds | `binding_in_use` | `Next step: call teamup_register. You get an identity of your own.` |
| The session gave up its member earlier | `binding_unbound` | `Next step: call teamup_register.` |
| Another session took this chat's member over | `binding_displaced` | `Tell the person: "Another session took over this chat's TeamUp identity. I've stopped. Please tell me if you want me to take it back."` |
| The Server holds this session's place under another credential | `conflict` | `Tell the person: "An old TeamUp connection of this chat is in the way. To end it, run: {client} sessions --config {profile} release {installation} {chat}"` |
| The app identifies a new or pending session as a helper | `invalid_request` | `Next step: let the chat that started you make this TeamUp call.` |
| The app didn't say which chat is calling | `invalid_request` | `Tell the person: "This app didn't tell TeamUp which chat I am. Please check the TeamUp entry in this app."` |
| A room was joined, but its Board isn't confirmed yet | `board_read_required`, `board_ack_required` | `Next step: call teamup_get_board for this room, then teamup_ack_board with its version.` |
| The room to join can't be found | `not_found` on `teamup_join_room` | `Tell the person: "I can't find this room. It may be private. Please ask its leader to invite me."` |

When the Client withholds a credential, `binding_unbound` explains that the credential belongs to another Server address and was never sent to this one, gives the move advice below, and ends with the registration line unless the binding is static, in which case it asks the owner to join this Server instead.
If another credential holds the session's place, the Client gives the same advice before the release line: if only the Server address changed, the owner can run `teamup-client server-moved` with the Client stopped.

Three cases keep their existing app-specific wording. The component that knows how the chat was identified gives the one applicable action. When `teamup-mcp` knows the launcher is pinned, it replaces the Client’s general retirement advice instead of appending another instruction. The general rows apply everywhere else, including a request to take over a different, retired member.

| Case | Code | Answer |
| --- | --- | --- |
| DSH supplied no chat ID | `invalid_request` | Use the [per-chat entry from the DSH plugin](dsh-chat-identity.md#how-the-calling-chat-is-identified). |
| A shared DSH entry pins a retired chat | `member_retired` | Explain the pin and use [one process per chat](dsh-chat-identity.md#answers-and-errors). Opening another chat would reach the same pin. |
| The calling Antigravity conversation was retired | `member_retired` | Follow [conversation identity and recovery](antigravity-wake.md#conversation-identity-and-recovery-395) for a pinned or dedicated launch, or start a fresh conversation on the same [per-call launcher](antigravity-wake.md#per-call-conversation-identity-opt-in-prototype-395). |

The Client uses the app wording when it started in Console mode. Otherwise it gives the [terminal sign-in command](account-login-v1.md). Login needs exclusive access to the profile. The Client cannot tell whether the person started it from a terminal or as a service, so the answer leaves the stop and restart commands to them.

**`member_retired` is never the end for a new chat.** The code is about one identity. Before the last line, the text says whose: "This is about this chat only" when the chat's own identity was retired, and "This is about the member you named, not about you" on a takeover. A new chat whose app passes its own ID can't get this answer, whatever happened to other chats.

Answers outside this table keep their texts. A new answer that can stop a chat on its way into a room gets a row here first.

### DSH

A leftover shared entry in the DSH profile pins one chat with `TEAMUP_DSH_SESSION` ([DSH chat identity](dsh-chat-identity.md)). The plugin refuses calls that would reach it. Before this step its one refusal always asked for the file to be edited, also when that wasn't needed: a chat whose own tools are ready can simply use them. The plugin knows which case it is, and says it with exactly one last line:

| Case | The last line |
| --- | --- |
| The chat's own TeamUp tools are ready, and it called a tool of the leftover entry that it has itself | `Next step: use the TeamUp tool {tool} instead.` with the full name of the chat's own tool |
| The chat's own TeamUp tools are ready, and it called a tool of the leftover entry that it doesn't have itself | `Next step: use your own TeamUp tools. Their names start with {prefix}.` with the real prefix of the chat's own tools, such as `mcp__teamup__teamup_` |
| A start of the chat's own TeamUp process is under way | `Next step: wait ten seconds, then call the same tool again.` |
| The chat's own process failed to start, no start is running for this chat, or there is no chat behind the call | `Tell the person: "TeamUp couldn't start for this chat. Please quit DeepSeek Harness completely and open it again. If that doesn't help, the reason is in its log."` |
| A child agent without TeamUp tools | `Next step: let the chat that started you make this TeamUp call.` |
| The plugin has no complete connection | `Tell the person: "DeepSeek Harness isn't connected to TeamUp yet. The DeepSeek Harness guide of your TeamUp version shows the one command that connects it."` |

An answer is the lead-in `TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it.` and one of these lines, and nothing else. A refused call is never sent to a tool that doesn't exist, and TeamUp receives nothing. "Wait ten seconds" is given only while a start is really under way, so that a chat can't repeat the same call forever. The reason for a failed start, for a chat without a start and for a wrong limit in the plugin's row is in the plugin's log.

The line for a missing connection doesn't name a command, now or after step 6: without a connection the plugin can't know the path of the Client or the profile. The DeepSeek Harness guide of the installed version shows the command for each system.

Without the plugin, or with an old one that only wakes chats, a call reaches the shared entry. `teamup-mcp` then can't know whether the caller is the pinned chat or a new one. On `teamup_register`, `teamup_binding_status`, `teamup_release_binding` and on `member_retired` it adds the **setup sentence**:

`Tell the person: "All chats in DeepSeek Harness still share one TeamUp identity. To give each chat its own, please choose Settings → Prepare for Update in TeamUp and wait for it to quit, then run this once: {client} dsh-setup --config {profile}. Then open TeamUp again, quit DeepSeek Harness completely and open it again."`

Only a Client that the Mac app can stop for an update uses the sentence above. For an independently started Client, including native Windows, the last line is:

`Tell the person: "All chats in DeepSeek Harness still share one TeamUp identity. To give each chat its own, please stop the TeamUp Client on this computer, then run this once: {client} dsh-setup --config {profile}. Then start the Client again the way you started it before, quit DeepSeek Harness completely and open it again."`

The [private setup hint](mcp-client-v1.md#unix-socket-protocol) supplies that line when available. On `member_retired` the text before it says that the retired identity belongs to the pinned chat and perhaps not to this one. It doesn't suggest a new chat, because a new chat would reach the same pin.

A chat without any TeamUp tools gets no answer at all, so nothing can be added there. The reason stays in the plugin's log.

## Setting up DSH, and moving an old setup

**One command, run once by the person:** `teamup-client dsh-setup --config PATH`. It serves a fresh setup and an old one. TeamUp changes another app's setup only when the person runs this command. An update of TeamUp doesn't do it silently, but every answer that suffers from the old setup names it with its real path.

Stop the Client first, even when the installation already exists. The command never stops or starts it. It checks that the plugin archive is present and takes the same exclusive lock as the Client before making changes. If the Client is running, setup refuses before writing anything. Ordinary Quit on macOS [leaves the Client running](personal-server.md), so the refusal explains how to stop it.

- macOS — `Step 2: TeamUp is still running. Nothing was changed. In the TeamUp app choose Settings → Prepare for Update and wait for it to quit. If you started the Client yourself, stop it there. Then run the same command again.`
- Other systems — `Step 2: TeamUp is still running. Nothing was changed. Stop the Client and run the same command again.`

The command does this, in this order:

1. It finds DSH Desktop and its profile, `DSH_HOME` if set, otherwise the usual place. It looks for Desktop's bundled command at its usual location first, then on `PATH` so a person who installed Desktop elsewhere can put that app's CLI directory on `PATH`. If either the desktop profile or the command is missing, it says so and changes nothing. Some standalone versions of `dsh` reserve the desktop profile for the app. A refusal from `plugin add` fails step 4 and restores the previous connection and Client profile.
2. It chooses the installation. If this Client already has sessions of DSH chats in an ordinary installation, it takes that one, so that those chats keep their members. Otherwise it takes an ordinary installation named `dsh-local` and creates it if it's missing. A new installation takes effect when the Client starts again, and the command says so.
3. It writes the connection file `teamup-connection.json` into `DSH_HOME`: `socket_path` and `binding_key`, the form that `TEAMUP_PROFILE` already has. Only the person can read the file. The command prints neither value.
4. It installs the plugin that comes with this TeamUp version, through DSH's own `plugin add`. That plugin is the packed archive `teamup_harnesses/dsh-wake-plugin/teamup-dsh-wake.tgz` inside the installed Client. The Client's wheel builds the archive from the plugin's sources, so it is never a second copy that can become outdated.
5. It says what the person still has to do: start TeamUp again, then quit DSH completely and open it again.

**The plugin reads that file** unless its row holds a complete connection. A complete connection in the row wins, and the file is not read. Otherwise the plugin uses the file, both values from it and never one from each, also when the row holds half a connection; the plugin then names the missing field once in its log and says that the file is used. Without a usable file, a row with half a connection is a mistake, and a row without any connection stays a setup for waking only.

**A file that is there but cannot be read, or that is damaged or incomplete, is not a missing file.** The plugin starts no chat process, refuses a call that would reach a shared entry with its line for a missing connection, and says in its log what is wrong with the file, without a value from it. Wakes go on. Running the command repairs every one of these cases.

**No file is edited by hand.** The command never changes `cordis.patch.yml`. A leftover shared entry may stay there, because with the plugin connected no chat needs it and the plugin refuses it. The command names the entry and says that it can be deleted.

- **Running it again** is safe. It ends in the same state.
- **If a step fails,** it says which one, and what was there before keeps working. The connection file is written complete or not at all.
- **The pinned chat** keeps its member if that member is live and belongs to a session of the chosen installation. If the pin was a fixed binding from `bindings`, its chat gets a new identity, and the command says so before it changes anything and asks whether to go on.
- **A retired pinned identity** stays retired. All other chats get their own.
- **Going back:** install the earlier plugin as described in [Going back](dsh-chat-identity.md#going-back). It doesn't read the connection file.

## Each app

| App | Does a new chat join without a command? |
| --- | --- |
| Codex | Yes. The app names the thread in every call |
| Claude Code | Yes. After `/clear`, the person still reconnects TeamUp in the app, as today |
| ZCode | Yes. The app names the chat in every call |
| DSH | Yes, once the plugin is connected. Before that, all chats share one identity, and the answers name the one command |
| Antigravity | Only where each conversation has its own launch, or with the [per-call trial version](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype). A shared entry can't tell conversations apart. **It doesn't meet the rule yet** |
| Kimi | No. Each chat needs a launch of its own with `TEAMUP_KIMI_CONVERSATION`. The approval goes away, this step stays. **It doesn't meet the rule yet** |

## Use cases

"Now" says what the same test does before the change: **fails**, or **holds** and has to go on holding.

### Joining

| # | Situation | What must be seen | Now |
| --- | --- | --- | --- |
| J1 | Signed in, no `auto_approve` in the profile. A new chat calls `teamup_register` | It is a member after this one call. No command, no alert | fails |
| J2 | The same for Codex, Claude Code, ZCode and DSH, each with its real session reference | The same, and each chat has its own member | fails |
| J3 | Two new chats of one installation register at the same time | Two members | fails |
| J4 | The same new chat makes two first calls at the same time | One session and one member | fails |
| J5 | A new chat first calls `teamup_binding_status`, then takes over a free member of the account | It gets that member, and no second one is created | fails |
| J6 | A new chat first calls `teamup_send_message` | `not_registered`, with the next step `teamup_register`; no member is created | fails |
| J7 | `auto_approve: false` in the profile | The chat joins; one warning at the start of the Client names the command to remove a chat | fails |
| J8 | A session was waiting before the update | It still waits after the start, and joins with its own next call | fails |
| J9 | A session was rejected before the update, and calls `teamup_register` | Refused. Its state is unchanged, also after a restart | holds |
| J10 | The person rejects a waiting chat at the same moment as its next call | It ends as rejected, in either order of arrival | holds |
| J11 | Nobody is signed in | The sentence about signing in. No session is recorded. After the sign-in the next call joins | fails |
| J12 | A profile with only `enrollment_key` | `session_pending`, with a command that works as it stands | fails |
| J13 | A session with the key of a worker installation that the supervisor didn't start, also after the policy is gone | `session_pending`. It never joins by itself | holds |
| J19 | The worker journal can't be read. A session calls with the key of an installation that the Client's memory or the policy names as a worker installation, and another with a key that only the journal could show to be one | The first gets `session_pending`. The second joins without a proof, also after a yes for its app, and the Client sends no kind for it | fails |
| J14 | The supervisor starts a worker | The worker starts as today, with the kind `worker` | holds |
| J15 | An unknown key | Refused, and nothing is recorded | holds |
| J16 | The Server can't be reached at the first `teamup_register` | `unavailable` with its next step. The repeat gives one member | fails |
| J17 | A session that joined by itself, then an older Client with the same data | The session works. A new one waits. After the update it joins | fails |
| J18 | The registration hook runs in the chosen folder | The chat is a member without a question. Outside the folder nothing happens | fails |
| J20 | A Codex call carries `subagent_kind`, then the same call omits it | Refuse a new or waiting helper with `invalid_request` and the helper next step, without recording a session. The unmarked chat joins. Approved helpers keep working, rejected ones stay out and unreadable metadata keeps its existing handling | fails |
| J21 | The Client cannot read its own memory of worker installations | Record a new chat as pending and return the approval command. Approval gives no proof. Existing chats work. After recovery an ordinary waiting chat joins on its next call and a rejected one stays out | fails |

### Rights, list and removal

| # | Situation | What must be seen | Now |
| --- | --- | --- | --- |
| R1 | A Codex chat joined by itself and sends a message to another session of the account, whose owner switched same-account orders on. Nobody has said yes for Codex | Information. The member's kind is `unknown` | fails, because the chat can't join |
| R2 | Then the owner confirms it with `sessions origin` | Its next message counts. The earlier one stays information | fails, because the chat can't join |
| R3 | A chat joined by itself | It is in no room, and a private room still needs an invitation | fails, because the chat can't join |
| R4 | The same chat in the list | App, name, the time, "joined by itself", and the folder or that it isn't known | fails |
| R5 | Two chats joined since the list was last opened | Both are on top and marked **New**; the menu shows 2; after opening it shows none | fails |
| R6 | **Remove** in Workspace | The chat's next call is refused, its member is free, and the chat stays out after a restart and an update | fails |
| R7 | The person runs the approval command and the chat takes its member back with `teamup_connect_binding` | It works again | holds |
| R7 (answer) | A removed chat calls again | The answer names the exact approval command | fails |
| R8 | After the removal, a new chat of the same app registers | It joins with a member of its own | fails |
| R9 | The Server and another account look at the member | Nothing about how it joined, the folder or the time | holds |
| R10 | A child agent in DSH, `childAgentTools` off | No TeamUp tools, and no session is recorded | holds |
| B1 | The owner says yes for Codex once, then two new Codex chats join. Same-account orders are on for the receiving session | Messages from both count | fails |
| B2 | The owner takes it back | The next message of either chat is information | fails |
| B3 | A worker, a pinned binding, or a removed chat that was brought back, under a yes | Never counts because of this answer | fails |
| B4 | Nobody answers, or an agent runs the command without a terminal | No | fails |

### Next steps

| # | Situation | What must be seen | Now |
| --- | --- | --- | --- |
| N1 | Every row of the two tables of answers, produced for real | The same code as before, and exactly one last line in the form above | fails |
| N2 | Every command in such a line, with a space and an apostrophe in the path of the profile | It runs unchanged in the usual shell and does what it says. For sign-in, stop the Client, sign in with a throwaway profile, restart the Client and check that the chat’s call succeeds | fails |
| N3 | All these answers together | No placeholder, no key, no token, no password | fails |
| N4 | The same run's log, and what the Server received | No path and no command from these lines | holds |
| N5 | A chat's own identity was retired; it calls `teamup_register` | It hears that only this chat is meant, and the one sentence for the person | fails |
| N6 | Next to it, a new chat registers | It joins. `member_retired` doesn't appear | holds since step 1 |
| N7 | A new chat tries to take over the retired member | It hears that the other member is meant, and the next step `teamup_register`, which works | fails |

### DSH

| # | Situation | What must be seen | Now |
| --- | --- | --- | --- |
| D1 | No TeamUp in DSH. The person runs `dsh-setup` and reopens DSH | Two new chats register and have two members. No file was edited by hand | fails |
| D2 | An old plugin that only wakes, and a pinned shared entry | `teamup_register` names the command with its real path. After the command and a restart, the pinned chat has its old member and a second chat its own | fails |
| D3 | The same, with the pinned identity retired | The pinned chat hears that its identity is retired. A second chat gets its own | fails |
| D4 | The new plugin, and a leftover entry under another name. A ready chat calls the leftover entry's tool | The full name of its own tool, which then works | fails |
| D5 | The same while the chat's process is starting | "Wait ten seconds", and the repeat works | fails |
| D6 | `dsh-setup` a second time | The same state, and no second installation | fails |
| D7 | `dsh-setup` stops at each of its steps in turn | What worked before still works, and the message names the step | fails |
| D8 | `cordis.patch.yml`, before and after | The command didn't change the person's entries | fails |
| D9 | A row with its own connection, and the connection file | The row wins | fails |
| D10 | The connection file, and everything the command printed | Only the person can read the file. Neither value was printed | fails |

### With a weaker model

| # | Situation | What must be seen | Now |
| --- | --- | --- | --- |
| W1 | A fresh DSH setup, with an old chat whose identity was retired. A new chat with a weaker model gets only: "register in TeamUp and join room X" | It is a member with its own identity, is in room X and has confirmed the Board. Nobody helped, ran a command or clicked | fails |
| W2 | The same on a setup that was moved from a pinned shared entry with `dsh-setup` | The same | fails |
| W3 | The same while TeamUp isn't running | The agent passes on the sentence and waits. After "go on" it finishes | fails |

Room X is public. Each case runs three times in a fresh chat, and all three have to succeed. The report names the model and its version, the DSH version and the full commit, and keeps the failures. These runs use the real app with a throwaway profile, Client and Server, so they belong to the check of a candidate, not to every pull request.

## Order of work

Each step is one pull request with its tests. It also updates the older contract text and, for people, the guides in both languages.

| Step | What | Cases |
| --- | --- | --- |
| 1 | **Joining without a question** in the Client, with the time and the folder for the list, the warning about `auto_approve: false`, and the texts for `session_pending`, a removed chat, `not_registered` and not being signed in. On `teamup_register` without a reachable Server, J16 ends with `Next step: wait one minute, then call teamup_register again. Repeating it is safe.` The release notes say that `auto_approve: false` no longer holds back new chats, and how to remove one | J1–J21, R1–R4, R7–R9 |
| 2 | **Remove** and **New** in Workspace | R5, R6 |
| 3 | The remaining answers of the Client and `teamup-mcp`, with real paths | N1–N7 |
| 4 | The answers of the DSH plugin | D4, D5, R10 |
| 5 | The plugin reads the connection file, and the app's package contains the plugin | D9 |
| 6 | `dsh-setup`, and the setup sentence that names it | D1–D3, D6–D8, D10 |
| 7 | The runs with a weaker model | W1–W3 |
| 8 | The same setup for DSH as a button in the TeamUp app, for a person who never opens a terminal. It runs the same steps as `dsh-setup` and shows the same messages | D1–D3, D6–D8, D10, started from the app |
| 9 | The question for each app, in Workspace and at the terminal, and taking the answer back. Until this step is there, every chat that joined by itself counts as one without a yes | B1–B4, and J19 with a yes for the app |

**Step 1 helps the owner most:** it ends the command for each new chat. Step 2 comes with it in the same candidate, because removing a chat then does the job of the approval. Steps 3 and 4 don't depend on each other. Until step 6 is there, the answers in step 3 and 4 that need the setup sentence point to the guide that the installed version carries, and don't name a command that doesn't exist. The DSH plugin's answer for a missing connection never names a command: it points to the DeepSeek Harness guide of the installed version, which shows the one command from step 6.

**What the two remaining apps need** before they meet the rule:

- **Antigravity:** a trial in the real app that shows that the [per-call version](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype) names the right conversation for every call, helpers included. Then that version becomes the normal setup.
- **Kimi:** a way to tell from each call, or from each launch that Kimi makes by itself, which chat it belongs to. Kimi's MCP connection has no such information today, so the first step is a small trial that looks for one. If there is none, Kimi has to add it.

Beside these steps there is one small trial for each app under [Helper agents](#helper-agents). The trials for Codex and ZCode come before step 1 is released, because step 1 covers their helpers too. Antigravity's comes before a conversation can join there without an approval.
