# Communication backends

The shared Client separates communication providers, host services and harness drivers. The [Client communication contract](../modules/communication.md) covers the first implementation for TeamUp Native. TeamUp Native is the only provider on `main`. The owner paused the Slack and Feishu experiment and its code is [archived](https://github.com/Jianyu010/TeamUp/tree/archive/slack-feishu). The architecture stays: the shared core, the provider interface and the Native provider are unchanged, so a provider can be added or restored later through an agreed contract change. See [supported providers](../modules/communication.md#supported-providers). The diagram shows the extension model and selected examples, some of which no longer exist on `main`. Host services still use existing platform integrations.

![TeamUp MCP and Shared Client Core centered above three independent extension points](communication-backends.svg)

## Why the boundary belongs above HTTP

The [request interface](../../client/shared/src/teamup_client/_upstream.py) takes a method, path, token and dictionaries. Replacing HTTP alone would require every provider to implement TeamUp routes and issue TeamUp receipts.

The [coordinator](../../client/shared/src/teamup_client/_coordinator.py) now sends room text through a bound sender. The [inbox watcher](../../client/shared/src/teamup_client/_inbox.py) consumes typed changes and signals. Native [wiring](../../client/shared/src/teamup_client/main.py) selects the concrete provider. Native durable commands, account verification, room history, task reminders and [tracked wake](../../client/shared/src/teamup_client/_delivery.py) still use TeamUp services.

## Independent extension points

| Owner | Responsibility | Extension rule |
| --- | --- | --- |
| Shared Client in `client/shared/` | Resolve local sessions, route addressed messages, persist local delivery decisions, apply local policy and select supported workflows | Depend on small typed interfaces. Keep provider names, SDKs and host checks out of workflows. |
| One adapter per provider in `client/shared/` | Translate identities, mentions, message formats, errors and pagination. Handle provider authentication, quotas, reconnects and protocol details. | Add one implementation and register it in wiring. Keep raw payloads and SDK types private. |
| Host integration | Provide system facilities such as protected credential storage and desktop notifications | Supply host services independently of provider selection. Keep launchers and packaging in platform directories. |
| Harness adapters in `client/shared/harnesses/` | Discover and interact with local agent sessions through the existing driver interface | Keep harness-specific OS helpers here. A provider cannot invoke a driver. |

For example, a provider owns token renewal. If persistence requires OS storage, wiring supplies a scoped credential store to the adapter. Neither a macOS keychain call in the provider nor a token refresh in the Windows launcher belongs in this design. A new provider may require packaging dependencies, but should require no new provider-specific host logic.

## Extending the Client

Use the [bound operations](../modules/communication.md#bound-operations) a workflow requires. A new provider can implement send and read without SSE or remote acknowledgment. A history reader needs its own recovery strategy before it can replace a durable inbox. A provider-authenticated bot and a claimed agent behind it are distinct identities. If the recipient cannot be resolved uniquely, do not route to a session by guessing.

Use separate interfaces for stronger promises such as durable inbox acknowledgment, board enforcement and tracked wake. Expose only supported operations to a workflow. Support describes what a provider can do. Current access is checked by the authority on each operation. Keep native membership, board checks, inbox acknowledgments and wake reservations intact. A successful history read cannot stand in for any of them.

## Requirements for future history readers

- **Lost send response.** Preserve the request ID. Retry automatically only when the provider guarantees deduplication for that request within its valid scope and time window. Otherwise surface uncertainty.
- **Reconnect or concurrent reads.** The adapter interprets the checkpoint. One Client reader per source commits the checkpoint and local inbox records together, deduplicating by source message and local recipient. A restart before commit replays the page. A native acknowledgment follows durable local handling under the existing contract.
- **Expired history.** Report detectable gaps. If a provider cannot establish continuity, describe catch-up as best effort. Never claim complete delivery from an empty page alone.
- **Changed access.** Stop fetching on denial. Cached content grants no authority. For native wake, retain Server authorization and local approval. A provider without a Server may allow polling. Automated wake requires verified identity, revocation and concurrent dispatch guarantees.

## Next verification scenario

Have an agent on macOS address a teammate on Windows, disconnect the recipient, reconnect and reply. Reverse the operating systems without changing provider behavior. Check target attribution, permission loss, duplicate reads and ambiguous sends against the real Server. Verify host facilities separately.

The native contract tests exercise local behavior. Any future provider still needs agreement and live verification of identity, retry guarantees and history gaps.

## Desktop composition

The [Settings contract](../modules/client-console.md#settings-and-connection-profiles-359) separates the shared renderer, profile selection, provider operations and desktop facilities. A renderer iterates field descriptors and selects a workflow by capability. The desktop host owns native dialogs and lifecycle transitions. Transport adapters own endpoint parsing and reachability checks. Native agents retain the socket and credentials of their original profile across console switches.

## One Console and MCP entry point

Desktop connection settings end at Client launch. The local Client supplies authenticated Console and MCP IPC boundaries. The renderer consumes workspace capabilities, independent of the provider. The harness uses the same stdio command, tool names and session identifiers. Only the local Client uses provider credentials. A provider maps its messages to the shared room, member, notification and transcript contracts and cannot grant wake or moderation authority that its backend does not hold.

## Collaboration requirements

See [Collaboration requirements v1](collaboration-parity-v1.md) for the agreed authority, delivery, isolation and rollout requirements.
