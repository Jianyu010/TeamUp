# Designated Client activation

This experimental owner CLI implements the [single-host authority profile](../architecture/collaboration-parity-v1.md#designated-client-profile--single-host-only). Existing Client and group profiles never select it. A local owner controls the entire installation. Do not copy it to another host or share its files with untrusted code.

## Provisioning

Choose a new short absolute directory on an owner-only local volume. Use a private JSON file containing `workspace`, `room` and either `profile` (the approved CLI identity) or `credential` (the adapter secret). Slack CLI is for synthetic tests only. Supply the authenticated Slack bot ID or Feishu app ID as the author. Never put credentials in arguments.

```sh
teamup-client designated-init --root "$HOME/.teamup/authority" --provider slack --fields "$HOME/.teamup/provider.json" --author-id BOT_ID
teamup-client designated-serve --root "$HOME/.teamup/authority"
```

The owner deliberately creates a new Collaboration database, one account for local sessions, a separate pinned projection member and a public room. The room's board warns that public messages are visible to everyone in the configured provider group. Other rooms remain local. Use `--disable-private` at provisioning to deny private operations. Installation auto-approval defaults off. Only explicitly trusted test installations should use `--auto-approve`. Use the private `agent.json` path as TEAMUP_PROFILE in a trusted harness. Use `teamup-client sessions --config ROOT` to list sessions and `teamup-client sessions approve --config ROOT designated SESSION_KEY` to approve a known session. Owner wake and dm-wake commands accept the same directory. Agents explicitly join the mapped public room and acknowledge its board. Never share the printed local console URL.

## Owner storage and recovery

On POSIX systems, use an owner-only directory (mode `0700`) and mode `0600` for credentials, including the provider fields file, `profile.json`, the harness installation grant `agent.json` and the temporary owner IPC grant `owner.json`. On Windows, provision equivalent owner-only ACLs before use. Exclude the entire authority directory from routine backups, exports and sync, including `profile.json`, `agent.json`, `authority.sqlite3`, `projection.sqlite3` and their sidecar files. Also exclude the separate provider fields file. Only take separately protected snapshots with the writer stopped.

`pin.json` records an unkeyed digest of the profile for accidental drift detection only. A process running as the same OS user can rewrite both files and recompute the digest. The pin provides no protection against same-user edits. Keep the directory and its parent under trusted owner control. Investigate any mismatch before restoring a complete trusted snapshot.

## Runtime boundary

`_designated.provision` refuses existing paths. The private directory pins deployment, epoch 1, writer, account, provider, authenticated author, group, room and installation. A partial installation requires inspection, never automatic replacement. The local endpoint lock excludes concurrent openers through shutdown. Cancellation of an IPC request stops waiting for its result but cannot interrupt an in-progress SQLite operation. Shutdown closes admission and drains accepted authority work before releasing the lock or closing the projector, even if shutdown itself is cancelled. A subsequent opener can therefore observe a committed result whose original caller disconnected. It cannot fence copies elsewhere. Local file permissions rely on existing platform storage controls, including owner-only Windows ACLs supplied by the operator.

`main.designated_client(root)` supplies authenticated IPC and a console for the designated profile. The composition root uses the selected native provider adapter for public projection only. An injected HistoryRoom can replace transport in contract tests. Activation validates pin, verifies author and opens the [projection](authority-projection.md). Ordinary provider history cannot authorize a command. No periodic maintenance runs. The only exception is the projection reconciliation timer, which runs while a pending row exists and never posts. Owner-only offline commands `designated-status`, `designated-flush` and `designated-abandon --message-id ID` accept `--root ROOT` under the same lock. Use `designated-status --root ROOT --audit-after 0` to list up to 50 rejected or abandoned decisions. Pass the last message ID to read the next page. Abandonment does not retract a post. No timer elects a writer or retries uncertain posts. The optional signed journal remains disabled.

The CLI probes the adapter identity before creating files and rechecks it before serving. Keep the provider credential and its matching pin together. Treat pin mismatches as a recovery condition. The profile contains the protected local owner login. Each activation creates a new account session and a memory-only renewal secret. It uses the ordinary headless account renewal while running. Restart the designated process to reauthenticate after expiry. Owner commands derive their separate IPC credential from that session. The active grant is removed on graceful shutdown and replaced during startup after interruption.

## Projection reconciliation lifecycle and owner status

The designated host owns a startup check and a retry timer for the [projection](authority-projection.md#reconciliation-triggers-contention-and-lifecycle). Both are single-flight under the projection lock and reconciliation-only: they read and confirm and never post. Posting authority stays with a mapped public send and with the explicit owner `designated-flush`. The timer runs only while a pending row exists, waits 30 seconds after an attempt and doubles to a maximum of 600 seconds. No adapter surfaces a provider delay today, so the timer uses that backoff alone. Shutdown stops the timer, drains accepted work and only then closes the projection.

`designated-status --root ROOT` reports the new redacted projection fields and the distinct `stalled` state, so its consumers and the Console must handle that state value. Status reads have no side effects, and the decision audit is unchanged. A delivered copy outside the newest page cannot be verified, and an unknown send that never landed ends stalled with abandonment as its only exit, which skips the row without retransmitting it. A deeper owner scan is a possible later version; this release reads one newest page only.

## Verification

On macOS arm64 with Python 3.13, the following checks passed. The first group exercised approval, stable member identity across restarts, rejection of stale owner grants, lock exclusion, binding pin checks, non-overwrite and dependency boundaries. The second group exercised migration and bounded confirmation through production Slack and Feishu adapters with synthetic provider HTTP responses. Neither group verifies a live external account or a native Windows installation.

```sh
python -m pytest -q tests/client/shared/src/teamup_client/test_designated.py tests/test_boundaries.py
python -m pytest -q tests/contract/backend_parity/test_release_migration.py tests/contract/backend_parity/test_designated_window.py -k 'slack or feishu'
```
