# Tracked DeepSeek Harness Wake

TeamUp Client owns batch selection, permissions, the Server reservation, and the dispatch journal. The Desktop plugin adapts the DSH Host's public Session Controller. DSH owns its native pending queue and turn history. The Client adopts the tracked queue capability only when the running plugin publishes `tracked-queue-v1` in the state file's optional `capabilities` array. A Client reads the capability at startup. The existing version 1 state file and `POST /wake` remain available so older Client and plugin versions can still deliver single mentions.

This contract operates on one TeamUp request and DSH session at a time. The Client derives a stable request ID of the form `teamup-wake-<64 lowercase SHA-256 hex digits>` from the dispatch marker. The plugin sends that ID to DSH as `requestId`. DSH preserves it as `rpcId` on the queued and claimed input and assigns a separate native `itemId`. The Client keeps the same TeamUp request ID for all revisions of one batch. The per-mention reply and completion keys remain the original TeamUp event IDs.

## Local bridge

All queue operations use `POST /wake/queue` at the same loopback origin and with the same private bearer as `POST /wake`. Every request has `action`, `sessionId`, and `requestId`. Use the same session ID and text limits as ordinary wake. The table lists the additional fields and the meaning of each result.

| Action | Additional fields | Result |
| --- | --- | --- |
| `submit` | `text` | `accepted` only after DSH acknowledges `prompt` with mode `queue`. DSH deduplicates the request ID. A new revision uses `edit`. |
| `observe` | Optional `itemId` | Inspect the current exact input and return `queued`, `in_progress`, `completed`, `failed_turn`, or `unknown`. |
| `edit` | `itemId`, `text` | Edit only the matching pending TeamUp occurrence. `updated` acknowledges the native edit. `blocked` means it is no longer an editable pending occurrence and the edit made no write. |
| `retract` | Optional `itemId` | Remove only a matching pending TeamUp occurrence. Return `retracted` only after DSH acknowledges removal. If the occurrence was claimed first, observe the matching turn instead. |

Successful protocol responses are JSON objects with `status`, `sessionId`, and `requestId`. A positive queue or turn observation and an acknowledged edit or removal also return the exact native `itemId` and the lowercase SHA-256 `digest` of that one plain-text input. An edit receipt fingerprints the replacement input. A removal receipt fingerprints the input observed before the native removal. The plugin uses the request ID, the supplied native ID when present, and the selected DSH session. It acquires pending evidence through `sessionController.state` and durable turn evidence through `sessionController.events`. A queue snapshot that already shows a steered input reports `in_progress` and offers no edit or removal for it. An identified turn settles only with its own terminal record. The bridge distinguishes a completed turn from DSH's recorded failure endings. A fork ending or an interruption that may have been synthesized by a cold history read supplies no settlement evidence. Missing, conflicting, or truncated evidence is `unknown`. When the Host has no live Agent for a session, its queue is unreadable until the Agent resumes. The bridge uses the available history and leaves an unmatched wake unresolved. The bridge returns evidence about this request alone.

The plugin uses DSH's pending-item mutation for edits and removal. A claim that wins before mutation yields a missing pending item, with no change to the active turn. It does not steer or cancel turns. Queue changes target a pending input whose native ID and TeamUp request ID both match. DSH checks that the occurrence is still pending. Its mutation does not compare the placement or text against the earlier observation, so the bridge reconciles any uncertain effect from the input DSH later exposes. The Client rechecks its authorization and journals the write immediately before a bridge edit or add. TeamUp's dispatch permissions and the DSH pending-item check protect distinct boundaries.

Malformed or unauthenticated requests are rejected before any mutation. The bridge can return `failed` for a definitive refusal before submission. A failed or lost response whose effect cannot be established is `unknown`, and a missing item alone does not prove removal or failure. The adapter distinguishes a missing capability from an uncertain write. It never submits a replacement prompt after an uncertain result. Existing Client reconciliation examines the matching content digest and preserves the old manifest when a turn claims it before an edit.

## Validation

Run the bridge and Client adapter tests against the same wire examples. In an isolated profile of the installed DSH Desktop Host, hold a turn active while TeamUp queues a batch. Verify an edit grows that same native occurrence, with the other harness queue entries kept in order. Then delay an edit until DSH claims the old payload. Verify that TeamUp observes the old turn input, settles that manifest, and delivers the later mentions once. Upgrade and restart the plugin and Client together to exercise the deployed path.


### Native observation

On macOS with DSH Desktop 0.2.2-rc.5, the Client and Server ran in disposable profiles with the bundled DSH Host and a deterministic loopback model. The first queued mention waited behind a held turn. A second mention expanded the same pending item, keeping both its request ID and native item ID. The resulting prompt held both mentions in event order.

Two later mentions reached the next growth checkpoint. A test relay delayed the Client's edit until DSH actually claimed the two-mention input. The bridge returned `blocked` and the Client observed that exact item in progress without submitting the tail again. After the claimed turn completed, the core settled the earlier manifest and made one new submission for the two remaining mentions. Each mention appeared in one native input and all four Client records reached `submitted`.
