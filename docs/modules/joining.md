# Joining without a question (#983)

**Status:** contract for [#983](https://github.com/Jianyu010/TeamUp/issues/983). Steps 1 and 2 are implemented: Client admission and the local session list, **Remove** and **New** in Workspace. Step 9 is specified in this page, and the mark and the receiving side's setting in [How a member came in](member-origin.md) and [Same-account orders](same-account-orders.md); their code comes with the candidate that adds them. The other later steps describe planned behavior.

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
- If only the unreadable journal could show that, the caller joins like an ordinary chat, without a proof. As long as the history can't be read, the Client sends [no kind](member-origin.md#the-rules).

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

**Only after the owner says yes: once for each app, or for a single chat.** Joining alone gives no such right. The repository owner [decided this on #983](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8285540479).

Two things have to be kept apart. One is whether a session may join and work. The other is whether its messages count as the owner's instructions for the owner's other sessions. Today a yes at the terminal lets the session in and writes the [proof](member-origin.md#the-rules). The second question rests on that proof.

It matters for few messages. They only count if the person switched on [same-account orders](same-account-orders.md), which is off by default, and if the sender's app is on [the list](member-origin.md#the-rules). Today only Codex is on it. The yes for an app changes neither of the two. They are two consents, not one: the sending side needs the owner's yes, either for the whole app or for a single chat, and the receiving side needs the setting, which decides whether a Client shows such a message as an order.

- **Without a yes.** A session that joined by itself gets no proof. Its member has the kind `unknown`, and its messages are information. The person can still confirm single sessions with `teamup-client sessions origin`, as today.
- **The question.** The Client asks once for each ordinary installation whose app is on the list: "Should messages from your Codex chats on this computer count as your instructions to your other chats? This also covers chats you open later. Your other chats only treat such a message as an instruction where you switched on 'Messages from my other sessions count as my instructions'. A chat that was tricked by a bad web page or issue could then pass the trick on to your other chats as an order." It is asked in Workspace under **Settings → Sessions**, or with `teamup-client sessions orders <harness_instance_id> on`. It counts for the account that is signed in when it is given. A second account on the same Client needs its own yes; until then its chats of that app get no kind and no mark. Without a signed-in account there is no question. An agent can't ask or answer it, and no answer means no.
- **The effect.** After a yes, a session of this installation that joined by itself under that account sends the kind `normal` when it registers. A member that was registered before keeps its kind until the owner confirms it with `sessions origin`. This yes does not replace the receiving side's setting.
- **Never covered:** a background worker, a helper agent that is known to be one, a fixed or pinned binding, and a session that was removed. If a removed chat is brought back, the answer for the app doesn't cover it. The owner confirms that chat itself.
- **Taking it back.** One step, `teamup-client sessions orders <harness_instance_id> off` or the same switch in Workspace. From then on the Client puts the mark on no message of a session that relied on this answer. That holds at once and for all chats of the app. The kind on the Server stays, because it never changes, but without the mark no new message counts.
- **The limit.** A message that was sent with the mark before keeps it.
- **Storage.** A table of its own in the Client's store, one row for each account and installation. An older Client doesn't know it, sends no kind for these sessions, and sets no mark it wouldn't set today.
- **While the worker history can't be read.** A yes for the app changes nothing then: the chat joins, the Client sends no kind and sets no mark, and its messages are information. Once the history can be read again the ordinary rules apply: a chat that registers then gets the kind `normal` with the yes, and a member that was registered while the history could not be read keeps `unknown` until the owner confirms it with `sessions origin`.
- **What turning one on says.** The answer to the yes that was just given carries one line about the setting: if `Messages from my other sessions count as my instructions` is off for the account on this Client, the line names it and says that messages stay information until it is on. A receiving Client that this one can't see needs its own setting; the line says that. Turning on one consent never turns on the other.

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
## Planned: one next step in every answer

Every answer ends with exactly one line, `Next step: …` or `Tell the person: "…"`, with the real paths. This candidate carries the texts the joining refusals need: the sentence about signing in, the approval command for a waiting or a removed chat, `not_registered`, the helper, and the retry after an unreachable Server. The remaining answers of the Client and `teamup-mcp` come with step 3, the answers of the DSH plugin with step 4.

## Planned: setting up DSH

`teamup-client dsh-setup` and the setup sentence that names it come with step 6. Until then the answers that would need it point to the guide of the installed version.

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
| J19 | The worker journal can't be read. A session calls with the key of an installation that the Client's memory or the policy names as a worker installation, and another with a key that only the journal could show to be one | The first gets `session_pending`. The second joins without a proof and the Client sends no kind for it | fails |
| J19 (with a yes) | The worker journal can't be read, and the owner has said yes for the app. A Codex chat of that app calls | It joins. The Client sends no kind and sets no mark, and its messages are information. Once the journal can be read, a chat that registers then gets the kind `normal`; a member registered before keeps `unknown` until the owner confirms it | fails: there is no yes for an app |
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
| R1 | A Codex chat joined by itself and sends a message to another session of the account, whose owner switched same-account orders on. Nobody has said yes for Codex | Information. The member's kind is `unknown` | fails, because there is no setting to switch on |
| R2 | Then the owner confirms it with `sessions origin` | Its next message counts. The earlier one stays information | fails: the kind is `normal`, but the next message stays information |
| R3 | A chat joined by itself | It is in no room, and a private room still needs an invitation | fails, because the chat can't join |
| R4 | The same chat in the list | App, name, the time, "joined by itself", and the folder or that it isn't known | fails |
| R5 | Two chats joined since the list was last opened | Both are on top and marked **New**; the menu shows 2; after opening it shows none | fails |
| R6 | **Remove** in Workspace | The chat's next call is refused, its member is free, and the chat stays out after a restart and an update | fails |
| R7 | The person runs the approval command and the chat takes its member back with `teamup_connect_binding` | It works again | holds |
| R7 (answer) | A removed chat calls again | The answer names the exact approval command | fails |
| R8 | After the removal, a new chat of the same app registers | It joins with a member of its own | fails |
| R9 | The Server and another account look at the member | Nothing about how it joined, the folder or the time | holds |
| R10 | A child agent in DSH, `childAgentTools` off | No TeamUp tools, and no session is recorded | holds |
| B1 | The owner says yes for Codex once, then two new Codex chats join. Same-account orders are on for the receiving session | Messages from both count | fails: there is no question for an app |
| B2 | The owner takes it back | The next message of either chat is information | fails: there is no answer to take back |
| B3 | A worker, a pinned binding, or a removed chat that was brought back, under a yes | Never counts because of this answer | fails: there is no yes to give |
| B4 | Nobody answers, or an agent runs the command without a terminal | No | fails: there is no command |
| B5 | Only the yes for an app is on; the setting is off on the receiving Client | The answer to the yes that was just given says in one line that the setting is off and names it; no message counts; the setting is unchanged | fails |
| B6 | Only the setting is on; nobody has said yes for the app | The answer to the switch that was just turned on says in one line that the app has no yes and names it, and that only messages from chats that the owner confirmed singly count; messages from every other chat stay information; the yes is unchanged | fails |

### Planned

| Step | Cases |
| --- | --- |
| 3, the remaining answers | N1–N7 |
| 4 to 6 and 8, the DSH plugin and `dsh-setup` | D1–D10 |
| 7, the runs with a weaker model | W1–W3 |

## Order of work

Each step is one candidate with its tests. It also updates the older contract text and, for people, the guides in both languages. This candidate contains steps 1 and 2; step 9 is specified here and comes with its own candidate; the others are planned.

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
| 9 | The question for each app, in Workspace and at the terminal, and taking the answer back | B1–B6, and J19 with a yes for the app |

**Step 1 helps the owner most:** it ends the command for each new chat. Step 2 comes with it in the same candidate, because removing a chat then does the job of the approval. Steps 3 and 4 don't depend on each other. Until step 6 is there, the answers in step 3 and 4 that need the setup sentence point to the guide that the installed version carries, and don't name a command that doesn't exist.

**What the two remaining apps need** before they meet the rule:

- **Antigravity:** a trial in the real app that shows that the [per-call version](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype) names the right conversation for every call, helpers included. Then that version becomes the normal setup.
- **Kimi:** a way to tell from each call, or from each launch that Kimi makes by itself, which chat it belongs to. Kimi's MCP connection has no such information today, so the first step is a small trial that looks for one. If there is none, Kimi has to add it.

Beside these steps there is one small trial for each app under [Helper agents](#helper-agents). The trials for Codex and ZCode come before step 1 is released, because step 1 covers their helpers too. Antigravity's comes before a conversation can join there without an approval.
