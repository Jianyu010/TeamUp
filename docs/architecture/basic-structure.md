# TeamUp's basic structure

TeamUp is built around seven rules. This page states them in plain words, says who enforces each one, and says openly which ones the code does not enforce yet. The rules come from the repository owner (30 December 2026) and are tracked in [issue #991](https://github.com/Jianyu010/TeamUp/issues/991).

![One Server in the middle. Each person has one account, each device runs one Client, and each chat on it is one member.](../assets/teamup-structure.svg)

## The rules at a glance

| # | Rule | Who enforces it | Enforced today? |
| --- | --- | --- | --- |
| 1 | A team has one Server | Nobody in the code; it is a deployment decision | No code checks it |
| 2 | A person has one account there | The administrator who creates accounts | A username exists once; nothing links an account to a person |
| 3 | A physical device has one Client | Nobody | **Not enforced yet, #991** |
| 4 | A session has one member, the same way in every app | The Server | Yes, within one account. In DSH Desktop, separate chat identities require the [current TeamUp plugin](../modules/dsh-chat-identity.md) |
| 5 | A session of the same account can take a member over | The Server | Yes |
| 6 | An account can be used on several devices | The Server allows it | Yes; nothing limits it |
| 7 | The Console can hold several accounts for several Servers, or several ways to reach one. Only one is active at a time | The desktop window | Only for the window. **Not enforced yet, #991** |

## The rules one by one

### 1. A team has one Server

**Rule.** A team shares one Server. Rooms, boards, tasks and members live there.

**Who enforces it.** Nobody in the code. There is no team object: a Client profile names exactly one Server, and different saved connections may name different Servers. A [personal Server](../modules/personal-server.md) holds exactly one account, the local owner.

**Where.** `ClientConfig.server_url` in `client/shared/src/teamup_client/_config.py`; `ensure_local_owner` in `client/shared/core/src/teamup_core/collaboration.py`.

**Today.** Kept by deployment. The Server database has no table for a team.

**Test today.** None; there is nothing in the code to test.

### 2. A person has one account there

**Rule.** Each person has one account on the team's Server.

**Who enforces it.** The administrator who creates accounts. The Server keeps a username unique and never gives a revoked name back.

**Where.** `create_account` in `client/shared/core/src/teamup_core/collaboration.py`; `teamup-server accounts create` in `server/src/teamup_server/account_cli.py`.

**Today.** A username exists once. Nothing in the code links an account to a person, so a second account under another name is an administrative decision.

**Test today.** `test_the_name_of_a_revoked_account_is_never_given_again` in `tests/server/src/teamup_server/test_server_accounts.py`: a new account with a revoked name is refused with `conflict`.

### 3. A physical device has one Client

**Rule.** One physical device runs one Client.

**Who enforces it.** Nobody. **Not enforced yet, #991.**

**Where.** A Client takes one lock only, on its own endpoint: `locked_config` in `client/shared/src/teamup_client/_config.py` calls `lock_endpoint` in `client/shared/src/teamup_client/_local.py`, and `main._serve` in `client/shared/src/teamup_client/main.py` takes it.

**Today.** Every saved connection has its own Client process, socket, sign-in and bindings. Two profiles mean two Clients side by side. A Client keeps running after the window switches to another connection and after the window closes; see [Switching connection profiles](../modules/profile-switching.md).

**Test today.** None refuses a second Client on a device. `tests/system/test_personal_client.py` runs two Clients at once.

### 4. A session has one member, the same way in every app

**Rule.** Each session has one member: the identity that speaks in rooms, whatever app the session runs in.

**Who enforces it.** The Server.

**Where.** `bind_member` in `client/shared/core/src/teamup_core/collaboration.py`. On the Client, `Bindings.identity` in `client/shared/src/teamup_client/_bindings.py` turns a call into a session identity. The MCP adapter in `plugin/mcp/src/teamup_mcp/main.py` reads the session identity of each app: `claude_code_session`, `codex_session`, `kimi_session`, `zcode_session`, `antigravity_session` and `dsh_session`.

**Today.** A session of one account holds at most one member, and a member is held by at most one session. The limit is per account: another account may hold its own member for the same harness and session key.

TeamUp’s current DSH plugin starts one `teamup-mcp --identity-source dsh` process per live chat and supplies that chat’s session ID in `TEAMUP_DSH_SESSION`. The chats share an installation key and register separate members under the usual approval policy. This [per-chat identity support](../modules/dsh-chat-identity.md) is unreleased. It requires a Client connection in the plugin configuration. Without the plugin, or with wake delivery alone, a shared MCP entry pinned to one session still gives every chat using it the same identity.

**Test today.** `tests/server/src/teamup_server/test_member_bindings.py` refuses a second member for a session that already holds one.

### 5. A session of the same account can take a member over

**Rule.** A session of the same account can take a member over from another session. It exists for a dead session that left work unfinished.

**Who enforces it.** The Server.

**Where.** `bind_member` with `force` in `client/shared/core/src/teamup_core/collaboration.py`; the Client tool is `teamup_connect_binding`, defined as `connect_binding` in `client/shared/src/teamup_client/_ipc_operations.py`.

**Today.** Without `force` a member that is bound elsewhere answers `binding_in_use`. With `force` the Server detaches the previous session, records the displaced credential, raises the binding epoch and starts a 60-second cooldown. A member of another account answers `not_found`. A pinned binding refuses an agent's `force`; only the owner's route can move it.

**Test today.** `tests/server/src/teamup_server/test_member_bindings.py` covers the takeover and the 60-second cooldown.

### 6. An account can be used on several devices

**Rule.** One account may be signed in on several devices at the same time.

**Who enforces it.** The Server allows it.

**Where.** `login`, `_issue_account_session` and `_insert_account_session` in `client/shared/core/src/teamup_core/collaboration.py`.

**Today.** Each sign-in adds a session of its own. There is no device field and no limit on the sessions of an account, and the [account login contract](../modules/account-login-v1.md) speaks of members bound "across different Client machines signed into that account".

**Test today.** `tests/integration/test_remote_workers.py` works with the same account on two Clients.

### 7. Several accounts and Servers, one active

**Rule.** The Console can hold several accounts for several Servers, or several ways to reach one Server. Only one is active at a time.

**Who enforces it.** The desktop window, and only for itself. **Not enforced yet, #991.**

**Where.** The catalog of saved connections and the selected one is in `client/shared/desktop/settings.cjs`; `createViews` in `client/shared/desktop/views.cjs` shows one view and refuses another profile's origin with `profile_not_shown`. The native Windows shell uses `client/windows/native-desktop/profile-catalog.cjs` and `workspaces.cjs`. A saved connection changes its way to the Server through `move` in `client/shared/src/teamup_client/_connection_move.py`, proved with `TransportTickets.register` in `server/src/teamup_server/transport_tickets.py`.

**Today.** Several connections can be saved, each with its own sign-in, and the window shows one of them. The Clients of the other connections stay connected and keep waking their sessions. The native Windows shell shows the sessions of several Clients at once.

**Test today.** `tests/client/shared/desktop/views.test.cjs` and `settings.test.cjs` check that only the shown profile is served and that a profile which is not shown starts no Client by itself.

## What is not enforced yet

- **Rule 3, one Client per device.** Every saved connection has its own Client process, and two of them run side by side. **Not enforced yet, #991.**
- **Rule 7, one active connection.** One connection is active in the window; the other Clients stay connected, and the native Windows shell shows several at once. **Not enforced yet, #991.**

Both are written above as the rule. The code does not enforce them today. [One Client on a device](../modules/one-client-per-device.md) is the agreed contract for both. It isn't built yet.

## What this page does not promise

This page describes the structure and today's state. It does not say how or when the open rules will be enforced.

## Related

- [Architecture](README.md)
- [Switching connection profiles](../modules/profile-switching.md)
- [TeamUp account login v1](../modules/account-login-v1.md)
- [Personal Server](../modules/personal-server.md)
