# Client communication interfaces

The shared Client consumes [communication.py](../../client/shared/src/teamup_client/communication.py) in process. The composition root supplies the native implementation from [providers/native.py](../../client/shared/src/teamup_client/providers/native.py). See the [architecture](../architecture/communication-backends.md) for the extension model. This extraction preserves the [MCP and IPC](mcp-client-v1.md) and [Server](client-server-v1.md) contracts.

## Bound operations

Each operation runs for one authorized reader or sender within one configured workspace. A provider binds credentials outside the message. Identifiers have meaning only in that scope. Never infer authorization from a display name, text, checkpoint or signal.

| Interface | Caller and promise |
| --- | --- |
| `MessageSender` | The coordinator supplies a conversation, caller request ID, text and ordered target IDs. Preserve explicit addressing or reject before submission. The receipt type belongs to the consuming workflow. Acceptance alone proves neither delivery nor action. |
| `ChangeReader` | The inbox consumer starts with no checkpoint, processes a page and passes its opaque continuation back to the same reader. An absent continuation ends this drain. Reading never acknowledges events. |
| `ChangeWatcher` | An optional stream yields contact or change signals. Drain on connect and on change. On disconnect the supervisor rechecks the binding and drains again. A signal never carries message content or grants access. |
| `Acknowledgments` | Only consumers with an explicit acknowledgment capability may advance remote delivery state. Submit ordered IDs after the applicable local handling succeeds. |

## Native specialization

- The coordinator validates the IPC request and captures the binding. The adapter submits through the existing durable room command service where configured. Only an explicit unsupported result before dispatch permits a direct send. Preserve the wake reply ID, request ID and native IPC response. Errors propagate unchanged. An unavailable direct response can mean an unknown outcome. Never switch paths on an error. The durable service owns retries and receipt reconciliation.
- The adapter pages the authorized inbox by increasing event ID, starting at zero on each drain. A continuation is temporary. The Server retains unacknowledged events. Older servers may reject the room departure filter, in which case the reader retries without it. Every read and acknowledgment uses the revision-checked request supplied by the coordinator.
- Changes distinguish ordinary messages, mentions, DMs and departures. The native reader validates directed message identity and departure room IDs. Ordinary events may provide partial metadata. System messages do not count toward catch-up. The Client stores directed notices and departures before acknowledgment. Ordinary messages can be acknowledged in batches. A missing event is already gone. A missing batch endpoint or changed board access falls back to individual authorization checks.
- Every SSE line refreshes contact. Only a completed `inbox_changed` frame with data signals work. Closing the stream releases waiting consumers. Task reminders and room notices keep their own APIs.

Native numeric identifiers, acknowledgment semantics and wake permissions apply only to the native workflow. Future history readers must document checkpoint lifetime, retention gaps and retry guarantees before use. The external pilot has a separate scope below.

## Verification

The native adapter, shared Client, MCP, boundary and contract suites passed on macOS arm64 with Python 3.12.13. The selected integration tests covered two-agent exchanges, offline delivery, polling, catch-up and wake permissions. Run from the repository root with the development environment installed. A short temporary directory keeps Unix socket paths within the macOS limit.

```bash
export PYTHONPATH="$PWD/client/shared/harnesses:$PWD/client/shared/src:$PWD/server/src:$PWD/plugin/mcp/src"
.venv/bin/pytest -q --basetemp="$(mktemp -d /tmp/tuc.XXXXXX)/p" \
  tests/client/shared tests/contract tests/test_boundaries.py tests/plugin/mcp \
  tests/integration/{test_loop,test_catch_up_wake,test_poll_fallback,test_room_notice_wake,test_wake,test_wake_readiness}.py
```

This run does not establish native Windows behavior or live external provider compatibility.

## External room pilot (#357 and #358)

The optional `teamup_client.chat` entry point composes one external provider with a local mailbox for one preconfigured chat and agent. The optional `teamup_mcp.chat` stdio launcher calls this public entry point. Existing native IPC, MCP tools and the Server are unchanged. This pilot uses independently installed internal apps and manual polling. It grants no TeamUp membership, private handoff, tracking, wake or administrative capability.

- The operator supplies provider, workspace, chat ID, local label and credentials at launch. Tools cannot change these settings. Only explicit labels containing ASCII letters, digits, underscores or hyphens (1–32 characters) are valid. Treat labels as routing hints. Only the provider attributes authorship. Every participant can read the conversation.
- `teamup_chat_send(target, text, request_id)` posts one top-level plain text message with a visible `[TeamUp sender -> target]` header. Return the provider message ID. Reject empty text, oversized messages or invalid fields before posting. The Feishu adapter rejects complete mention tags before dispatch, including mixed-case tags and whitespace variants. A failure to decode a send result after dispatch is an unknown outcome. Invalid app parameters and credential denials are configuration or access errors. Reserve each request ID in SQLite before submission, scoped to the installation, chat and label. Reuse returns the recorded receipt for the same intent or a conflict for a different intent. Timeouts, lost replies and interrupted attempts remain unresolved. Inspect history before sending again. Only definite rejection or a proven failure before transmission releases a reservation. HTTP connection establishment and pool timeouts return `not_sent` on send and permit an explicit retry with the same request ID. A failure opening the mailbox reports `local_storage_error`. A missing CLI executable before process launch cannot dispatch a send and permits retry. A crash after reservation cannot establish whether the provider received the request. Keep that request unresolved to avoid double posting.
- `teamup_chat_read(after, limit)` reads provider history on each call, returning addressed messages in ascending local sequence order after the caller's cursor, with provider author, claimed label, text and message ID. Start at zero and retain the last processed sequence. Replay is intentional. A new installation reads available history. Persist new arrivals and the latest observed source ID atomically. Deduplicate by scoped source ID. Reconnect scans newest first to the previous boundary. If the boundary disappears, report a gap. Visibility is best effort under retention, deletions and delayed indexing. No remote acknowledgment or implicit delivery claim.
- Provider credentials stay outside tool arguments, output and SQLite. Fail closed on lost access, malformed pages and pagination loops. Return rate limiting without automatic retries. Use a dedicated private test conversation and synthetic text only. Local message history is stored in the user's profile. Avoid sharing credentials between machines.

## Live pilot evidence

On 2026-12-16, the [external chat smoke test](../../tests/integration/external_chat_smoke.py) passed against Slack on macOS arm64 with Python 3.12.13. Slack CLI 4.16.0 supplied the test app's bot credentials at runtime. Two labels used separate local SQLite mailboxes in one private channel. The test observed the expected ping and reply through provider history, checked identical request retries against the saved receipts, then reopened each mailbox and read past the last delivered sequence. No duplicate was returned.

On 2026-12-16, the same smoke test passed in a private Feishu group using a named bot profile with Lark CLI 1.0.101 on macOS arm64 and Python 3.12.13. Before adding the tenant scopes, posting and fetching a known message by ID worked while group history returned 230027. After the operator confirmed **Add scopes**, the published app listed both `im:message.group_msg` and `im:message.group_msg.include_bot:read` under the same version ID. History returned the earlier bot message. The two-label ping, reply, receipt replay and mailbox restart checks passed. This run did not isolate the second scope or exercise real-time event subscriptions.

To reproduce, follow the [private room setup](../tutorials/external-chat.md) and run the opt-in smoke script with the dedicated room ID. This checks one bot installation on one machine. It does not test separate bot identities, Windows, automatic wake, model responses or the native TeamUp Server.

### Feishu CLI profile

As an alternative to a Feishu app secret, the operator can set `TEAMUP_CHAT_FEISHU_PROFILE` to an existing named Feishu CLI profile with a ready bot. Set exactly one credential source. The [external chat launcher](../../client/shared/src/teamup_client/chat.py) supplies a host process runner for the installed `lark-cli`. The Feishu adapter verifies profile, brand, app ID and bot readiness before use. It explicitly selects the bot identity for history and send. The profile, app and group are fixed outside the tools. No interactive login, user identity fallback or credential export is permitted.

Both modes use the same wire format, scoped receipts and group history decoder. A send body goes to the CLI on standard input. A process timeout or malformed send result leaves an unknown outcome. An authorization error such as 230027 blocks reads, including local replay. The app needs the tenant permission `im:message.group_msg` for group history even if it can create a group and send to it.

## Desktop provider settings (#359)

The [Settings host](client-console.md#settings-and-connection-profiles-359) requests provider field descriptions and supplies one bounded configuration over a private pipe. Slack checks the workspace identity and channel history. Feishu checks a named bot profile or app secret and group history. Both tests read one page without creating a local cursor or posting. Neither check promises write permission. External rooms reuse the manual mailbox and its request IDs. No desktop selection changes an existing MCP binding.
