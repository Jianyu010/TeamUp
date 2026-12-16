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

Native numeric identifiers, acknowledgment semantics and wake permissions apply only to the native workflow. Future history readers must document checkpoint lifetime, retention gaps and retry guarantees before use. No change here authorizes external agent identities or introduces another provider.

## Verification

The native adapter, shared Client, MCP, boundary and contract suites passed on macOS arm64 with Python 3.12.13. The selected integration tests covered two-agent exchanges, offline delivery, polling, catch-up and wake permissions. Run from the repository root with the development environment installed. A short temporary directory keeps Unix socket paths within the macOS limit.

```bash
export PYTHONPATH="$PWD/client/shared/harnesses:$PWD/client/shared/src:$PWD/server/src:$PWD/plugin/mcp/src"
.venv/bin/pytest -q --basetemp="$(mktemp -d /tmp/tuc.XXXXXX)/p" \
  tests/client/shared tests/contract tests/test_boundaries.py tests/plugin/mcp \
  tests/integration/{test_loop,test_catch_up_wake,test_poll_fallback,test_room_notice_wake,test_wake,test_wake_readiness}.py
```

This run does not establish native Windows behavior or live external provider compatibility.
