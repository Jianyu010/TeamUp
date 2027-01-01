# Core command journal v1 (#398)

This experimental contract covers an opt-in authority-host API only. No provider, HTTP, MCP or UI caller enables it. [Room sync](room-sync.md) keeps its existing wire contract. The [parity gate](../architecture/collaboration-parity-v1.md) stays closed. This is an ordered journal of committed command receipts. It cannot yet reconstruct the domain state.

## Ownership and atomicity

The trusted local host obtains the deployment UUID via `Collaboration.deployment_id` during offline provisioning. It supplies `command_journal=CommandJournal(deployment_id, epoch, key_id, sign, verify)` to the core. Pin the deployment, positive epoch and key identifier outside the database. Both callbacks are trusted local operations over bytes. They must use the provisioned signing key and pinned verifier without reentering the core, network I/O or external writes. Only literal True verifies. Do not provide this interface to network clients. Quiesce other writers before enabling, disabling or restoring. Never run a second deployment writer or replace a live file.

Off by default. Disabled initialization creates no new schema and does not sign or change any wire reply. Enabling adds only `room_command_journal` to the same database, with a signed pin record at sequence 0. No backfill. A downgrade ignores this table. Commands accepted while disabled, including before provisioning, have no journal evidence. Rolling back or losing a signed suffix requires a new trusted baseline before any future replication. No failover or pin rotation in this version.

The sole write owner is `Collaboration.submit_room_command`. It authenticates the actor and reauthorizes retries. The existing `room_command_receipts` key (server generation, member ID, operation UUID) and keyed fingerprint over normalized kind, room and parameters are the only retry decision. An external request must map one-to-one to that operation UUID. Enabled hosts require the canonical lowercase UUID that the Gateway already supplies. Other operation IDs fail with invalid_request before persistence. A matching retry returns the stored receipt and never signs, allocates a new sequence or repeats the mutation. A changed intent keeps the legacy `conflict` error. Only the future shared transport boundary may translate a fingerprint mismatch to `idempotency_conflict`.

At startup and inside each enabled command’s SQLite BEGIN IMMEDIATE, verify the full committed prefix from genesis through the head before any command mutation or receipt replay. Validate the pin and signature of every record, contiguous sequence numbers and all predecessor digests. This deliberately costs O(n) verification work per submission (including retries) for n retained entries, holds the write lock during verification and can limit throughput as history grows. No trusted checkpoint or suffix recovery exists in v1. Allocate the successor of the verified journal head and sign the receipt after domain mutation and receipt insertion, before commit. Missing signing material, exceptions, failed verification, inconsistent pin or journal corruption fail closed with `JournalError` and roll back all three writes. The host must not retry a failed command through a journal-disabled writer. Keep any out-of-band backup reconciliation side effects separate. The optional file-based backup reconciliation ledger is incompatible with this experiment because SQLite rollback cannot undo an external append. Configuring both fails at construction.

## Local read and recovery

`Collaboration.journal_page(after=0, limit=100)` reads committed records in ascending sequence, exclusively after a nonnegative integer cursor, up to 100 per page. The authority host keeps its own durable last-acknowledged sequence and digest. An empty page means caught up. The page reader verifies its cursor record and returned chain segment, not the prefix before the cursor. Verify the cursor digest against the trusted prior checkpoint and verify the chain and pinned signature before consuming. A cursor ahead of the journal fails closed. Replays after a crash between publication and cursor persistence must be deduplicated by pin, sequence and digest. No in-memory callback is a durable publication mechanism.

`JournalEntry` contains sequence, previous digest, canonical signed bytes and signature. Digest is SHA-256 of the signed bytes. The canonical compact sorted ASCII JSON binds a version domain, deployment, epoch, key ID, sequence, previous digest, actor and the existing minimized room-command receipt (generation, operation UUID, kind and returned object IDs or version). Genesis uses a null actor and receipt and empty previous digest. Never copy request bodies, bearer credentials, fingerprint secret, raw invitation tokens, or fingerprints. Keep records local and private. No provider-group publication. A later replica protocol must carry signed versioned effects including assigned IDs, timestamps, deletions and grants, apply only those effects in sequence and never rerun commands.

Keep the complete authority snapshot including `room_command_secret` and native receipts for same-generation recovery. Only full authority restores receive that secret. Replica snapshots must exclude it. A generation change, including a copied database reopening on a different inode, retains native invalidation rules. Never bypass them to recover a receipt. Retain journal history for the deployment lifetime, with storage linear in signed receipt volume. The local database is trusted against deletion and rollback. Detecting a valid older snapshot requires an independent high-water mark.

## Write coverage

Only durable commands in this set create signed receipts. Direct calls to the same domain methods do not. Every write transaction owner is classified below. Helpers inherit the invoking owner's classification. Replication remains blocked until all required effects and time-driven changes are covered.

- Journaled kinds: `create_room join_room leave_room remove_member publish_board acknowledge_board send_message create_task join_task record_task_progress finish_task handoff_leadership confirm_room_leadership invite accept_invitation revoke_invitation`
- Journal owner: `submit_room_command`
- Replicate later: `create_account disable_account set_account_admin set_server_deploy grant_console_read revoke_console_read set_maintenance_grant grant_transcript_read revoke_transcript_read enroll record_member_origin rename_member set_room_responsibility retire_member retire_self release_member_binding owner_release_member_binding bind_member set_member_wake create_room create_linked_room extend_room_lease handoff_room_leadership sweep_room_leadership appoint_room_deputy propose_trusted_pool_change confirm_trusted_pool_change update_trusted_pool_directly update_room_visibility grant_room_visibility grant_room_visibility_as_account revoke_room_visibility enable_room_visible_to disable_room_visible_to reject_trusted_pool_proposal recover_room_leadership join_room leave_room remove_room_member sweep_child_rooms archive_room archive_inactive_rooms sweep_private_rooms _purge_expired_private_rooms revive_private_room delete_private_room_archive publish_board read_board confirm_board send_message open_dm send_dm publish_worker_offer invite_to_room revoke_room_invitation create_room_share revoke_room_share redeem_room_share expire_due_dms create_task join_task report_progress finish_task scan_task_reminders inbox acknowledge_event complete_event wake_batch wake_attempt acknowledge_room_messages expire_due ack_room_notice check_in start_liveness sweep_liveness prune_room_log`
- Local only: `_adopt_ledger _tell_witness_of_loss _ensure_delete_indexes retry_storage audit_console_logs console_transcript record_leadership_heartbeat claim_task_reminder`
- Authority internal: `_initialize ensure_local_owner open_local_owner_session change_password reset_account_password _issue_account_session renew_account_session issue_console_session approve_private_retention rotate_server_generation reconcile_restored_database leave_out_time_off`

In a serving Server, any of these write transactions can also move the room deadlines by the [time without the Server](room-archive.md#time-without-the-server). That is a time-driven change of the authority, as the sweeps are.

[Private-room shares](focused-rooms.md#shareable-private-room-tokens-422) use direct
authority transactions. Issuance, revocation and redemption remain outside the
signed command set. Future replication must preserve their access rules, including
single use, membership changes and departure fences, without copying raw tokens
or replaying redemption requests. Listing shares is read-only.

[Worker offers](managed-workers.md#share-at-join-or-later) use the direct
`publish_worker_offer` transaction to publish, renew or withdraw availability.
The first publication also writes a private message to the leader. Future
replication must preserve the original expiry and the single notification
without replaying the request. Restoring an offer cannot grant permission
to launch a worker. The receiving Client checks its own authorization.

## Verification

Guard the inventory against new write paths. Verify flag-off schema and wire behavior, downgrade, authorization, pin mismatch, signing failure, concurrent sequence continuity, changed intent and restore with late retry. Exercise crashes before journal insertion, before commit, after commit before publication and after publication before cursor advancement. A crash leaves both receipt and mutation or neither, and recovery must never create another task number.

On macOS arm64 with Python 3.13, the following focused suite passed 79 tests. The crash tests use disposable SQLite files and separate processes. The signing fixture is test-only. No deployment keys or provider credentials participate.

```sh
python -m pytest -q tests/client/shared/core tests/contract tests/test_boundaries.py \
  tests/server/src/teamup_server/test_room_commands_http.py \
  tests/server/src/teamup_server/test_restore_reconciliation.py \
  tests/server/src/teamup_server/test_private_room_expiry.py
```
