# TeamUp Server backup and recovery

[简体中文](server-backup.zh-CN.md)

> Snapshot and restore run on POSIX and Windows hosts. The off-host receiver, scheduled off-host backups and the server update service are POSIX-only.

## Windows host (#492)

Snapshot and restore are implemented. Scope lists the POSIX-only operations. The authoritative privacy
policy is [Windows Server storage privacy](../architecture/windows-server-storage-proposal.md).
This section states only how backup, restore and migration fit that policy.

- **Solo install first.** A single user runs Server and Client on their own PC.
  The signed-in user owns a fresh private directory. Use the proposal's
  `provision` and `verify` operations as the setup path; they ship in the same
  release as the Windows startup refusal, never after it. Run them unelevated:
  `teamup-server provision --path "%LOCALAPPDATA%\TeamUp-Server"` once on a
  fresh directory, then
  `teamup-server verify --path "%LOCALAPPDATA%\TeamUp-Server"`
  (in PowerShell write `"$env:LOCALAPPDATA\TeamUp-Server"`).
  Do not use `%LOCALAPPDATA%\TeamUp`: that is the native Windows Client's own
  folder, and the Server's folder must hold nothing else.
  `C:\ProgramData\TeamUp` is refused, because Windows lets every user add
  files to `C:\ProgramData`
  ([#662](https://github.com/Jianyu010/TeamUp/issues/662)).
  Another location works when every parent folder, up to but not including
  the drive root, is owned by your own account, `SYSTEM`, `Administrators` or
  `TrustedInstaller`, and gives no other account a right to change it.
  A parent that names Domain Admins or another account directly is refused.
  Inspect the entries with `icacls <parent>` and the owner with
  `(Get-Acl <parent>).Owner` in PowerShell; `icacls` does not show the owner.
  When `provision` or `verify` refuses a parent, the message names the folder
  and the account. When the Server refuses to start and prints only a category
  such as `private_path_acl_unsafe`, run `teamup-server verify --path <root>`
  to see the cause.
  A folder that an administrator created without elevation is owned by that
  administrator's personal account, so a Server that runs as a different
  account is refused there even after the entries are restricted. The same
  happens to a profile still owned by an old account after a migration. Give
  the folder to a trusted owner with `icacls <parent> /setowner <account>`.
  Giving a folder to an account other than your own needs an elevated prompt.
  Elevate for that one command only, then close the prompt.
  Standalone Windows operators install the `teamup_server` package alongside
  the ops scripts; the POSIX receiver does not need it.
  Do not run `provision`, `verify` or the Server elevated: the folders and
  files they create can then be owned by `Administrators` instead of your
  account, and the owner-only check refuses them. Service-account provisioning is deferred until an elevated
  second-account test exists and is not documented as supported here.
- **Owner-only access.** Only the owner SID may have access. `SYSTEM`,
  `Administrators`, `Users` and every other trustee are rejected, including
  inherited and inherit-only grants. Missing, null or unreadable DACLs,
  reparse points, extra hard links and unsupported filesystems fail closed.
  The Server verifies before opening SQLite and never repairs silently.
- **Private creation.** Every private root, staging directory and archive is created with the approved
  private descriptor; SQLite sidecars inherit that access from the verified
  directory at creation. A later chmod or ACL rewrite is not enough. Python's `os.mkdir(mode=0o700)` on Windows
  grants `Administrators` and `OWNER RIGHTS`, so the implementation must create
  with an explicit descriptor. Test fixtures follow the same rule.
- **Every database-opening command.** `teamup-server`, `accounts`,
  `rotate-sync-generation`, `reconcile-restore` and `maintenance-notice` verify
  the directory, database, sidecars, maintenance-notice store and private
  archive before opening SQLite. A refusal uses
  a stable error category and never prints a raw path.
- **Existing deployment.** This is a migration, not first setup. The order is:
  stop the old Server and all writers; run the standalone checker against the
  stopped main database; on success install the new release without starting
  it; run `teamup-server provision --path "%LOCALAPPDATA%\TeamUp-Server"
  --for-migration`; recheck each source and copy only the database files;
  verify the copies; start the new Server. A synthetic notice readability
  check belongs in acceptance, not in production data. Copy only
  `scripts/ops/check_windows_migration.py` from the target release's tagged
  source and run it with the current release still installed; it uses only the
  Python standard library. Exit 2 (inconclusive) or 3 (blocked) stops the
  migration, as do a nonempty WAL or any rollback journal, even if a disposable
  copy recovers. A 0-byte `-wal` and a `-shm` (which need not be empty) left by
  the checker stay in place and are not copied or deleted. Run the checker only
  against the main database. For `<db>.maintenance-notices.sqlite3`, skip only
  when it is absent with no sidecars; stop on orphan sidecars, a zero-length or
  unreadable file, any rollback journal, a nonempty WAL or any uncertain state.
  The fresh root has no first-setup marker. Copy the database and the
  maintenance-notice database as the owning account, rechecking the actual
  file and its own sidecars before each copy. Restore and migration may
  populate this marker-free root;
  if a marker exists, consume it durably first or refuse. Deployments with any
  recorded `artifact_path` cannot migrate yet, even if `private_archive_dir`
  is no longer configured: the database stores each archive's full path in
  `artifact_path`, so a database-only copy leaves the archives in the old
  location and moving them breaks those paths. Affected operators stay on the
  current release until migration is supported and check for recorded paths
  before installing the new version. Refuse such a migration with a clear
  category and leave the original intact. Keep the original until the new copy
  serves, then delete or secure the old copy because it is still readable
  private data.
- **Before installing the Windows release.** With the current release still
  installed, run `python scripts/ops/check_windows_migration.py --db PATH`.
  It opens the database read-only, prints no paths, and returns `status: ok`
  or `status: migration_blocked` with a count of recorded archive paths.
  Exit 2 is inconclusive: stop. Exit 3 is blocked: stay on the current release.
  These two belong to the checker. Exit 4 is `published_unconfirmed` from
  snapshot/restore: inspect the destination, never retry automatically. Exit 5
  is `shutdown_drain_timeout` from serve: stop new writers, wait for confirmed
  process exit before copying, restoring or restarting. Put these in the
  release notes.

- **Publication.** Stage a private temporary file in the destination
  directory, verify it, then publish with a verified-handle, same-volume
  rename that never replaces an existing name. An existing name, including a
  reparse point, is a conflict. Recheck identity after reacquisition; if the
  destination cannot be re-verified, report `published_unconfirmed` (exit 4)
  and do not retry automatically. A pre-publication failure leaves the
  originals intact and no partial destination; after a rename, retain the
  destination for inspection. If the database was published but staging
  cleanup then fails, keep exit 0 and print no success text on stdout; print
  one path-free stderr warning that private staging was retained. If
  publication was unconfirmed, keep exit 4 and print the same warning. A
  pre-publication failure keeps its original error. A clean check can leave a
  zero-byte `-wal` and a nonempty `-shm`; leave both in place.
- **Scope.** Snapshot, restore and the Native migration cell use the shared
  check. POSIX directory FDs and `os.link` stay POSIX-only; Windows uses the
  publish path above. The Linux receiver, scheduled off-host backups and the
  update service remain POSIX-only in v1.

### Compatibility change: Windows startup refusal

Refusing to start is new on Windows; POSIX startup behavior is unchanged. For
an existing Windows deployment with a permissive directory, follow the
existing-deployment steps above in order. Starting the new Server against the
old directory will be refused.

**Tests.** A solo owner-only directory starts and serves a loopback request.
Owner mismatch, `SYSTEM`, `Administrators`, inherited or inherit-only grants,
a reparse point, an extra hard link and an unsafe sidecar are refused. A
published file passes the same check, and `accounts` refuses an unsafe
directory while creating nothing. The new root and staging directory are
checked at creation, not after a chmod. The offline copy of an existing
deployment is tested, including the archive refusal case. Snapshot and restore round-trip on Windows;
the Native `migration` cell runs there. The POSIX suite runs unchanged.

Backups are opt-in operational tooling. TeamUp Server, Client, and MCP can be installed and upgraded independently of the backup job. Collaboration owns application access to the live database, which stays on the source host. A backup is a read-only snapshot taken through SQLite’s online backup API under the OS identity that owns the database.

## Take a snapshot

Run the command on the database host as the database owner. Use a private directory for staging. The production capture stages in RAM. The destination parent must already exist, belong to the current OS user, and deny access to group and other users.

```sh
install -d -m 700 "$HOME/teamup-backup-staging"
python3 scripts/ops/snapshot_sqlite.py \
  /path/to/live/teamup.db \
  "$HOME/teamup-backup-staging/teamup-20261126T081500Z.sqlite3"
```

Use a new destination path for each run. The command captures committed writes even when they still reside in the WAL. The live database keeps its journal mode. The command creates a standalone destination with mode `0600`. Success means SQLite's integrity and foreign-key checks passed and the destination was published. An existing destination or SQLite sidecar is an error and stays intact. If capture or validation fails before publication, the command returns a nonzero exit code and publishes no snapshot. If publication succeeded but the destination cannot be re-verified, it reports published-but-unconfirmed, retains the destination, and forbids automatic retry; inspect it before choosing a fresh path.

Treat the snapshot as production data. It includes private conversations and authentication records. Restrict access to recovery operators. Transfer snapshots only over the authenticated SSH connection to the backup host.

## Verify a restore

1. Copy the snapshot into a private staging directory in the isolated recovery environment. Verify the recorded checksum and run `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on the restored file. Expect `ok` and zero foreign-key violations.
2. Make a disposable working copy and start the matching TeamUp Server on loopback with an isolated runtime configuration. Use an authorized recovery identity to verify representative room and task history through the TeamUp API.
3. Record the recovery point and time needed to recover. Keep the original backup for further attempts. Review credentials, retention, and pending delivery state before reopening a restored service to clients.

When a restore publishes a new database file, TeamUp detects the file change at startup and rotates the room synchronization generation. If you restore data in place while preserving the file identity, run `teamup-server rotate-sync-generation --db /path/to/teamup.sqlite3` while the Server is stopped and before reconnecting any Client. Previous-generation cursors and durable commands then require recovery through the room sync contract. A restore to a point before a private-room share redemption drops the admitted member and revokes the share, with no notice to that member; review affected memberships after promotion.

Off-host storage, hourly scheduling, and alerting are tracked in [issue #88](https://github.com/Jianyu010/TeamUp/issues/88).

## Scheduled off-host backups

Choose an independent Linux receiver with durable storage. The receiver starts each SSH connection to an operator-configured source and saves the resulting snapshots in its own local backup directory. The operator enables scheduled transfers by installing and starting the receiver timer. Each deployment supplies its own hosts, database paths, and SSH credentials in local configuration files kept out of Git.

Use a dedicated SSH key restricted to a server-side dispatcher. The dispatcher accepts only the exact configured source names, runs the associated capture command as that database's owner, and permits no shell, forwarding, or arbitrary paths. Each capture takes a standalone snapshot in a private RAM-backed directory. The SSH response carries the snapshot on stdout and one `TEAMUP_BACKUP_SHA256 <hex>` line on stderr. A nonzero exit invalidates the response.

The receiver verifies the snapshot digest for each source before publishing one timestamped generation and its receipt. A failed run leaves previous generations available. Use a timer to request the configured sources hourly, keep all generations for seven days and the latest generation for each UTC day through day 30, and check for staleness after two hours. Keep the receiver directory private and run the restore command in an isolated recovery environment. Files are stored as SQLite on the receiver.

### Install the source command

1. Install `snapshot_sqlite.py`, `capture_backup.py`, and `dispatch_backup.py` together in a root-owned directory such as `/usr/local/libexec/teamup-backup`. Create a dedicated SSH account with a locked password and an empty, root-owned home. Install only the backup receiver's public key for this account.
2. Put the allowed sources in a root-owned JSON file such as `/etc/teamup-backup/sources.json`. Each name maps to the existing database owner and configured database path. Replace the sample labels, owners, and paths with those from your own installation.

   ```json
   {
     "primary": {"owner": "teamup-primary", "database": "/srv/example-teamup/primary.sqlite3"},
     "secondary": {"owner": "teamup-secondary", "database": "/srv/example-teamup/secondary.sqlite3"}
   }
   ```

3. Prefix the receiver key in `authorized_keys` with `restrict,command="/usr/bin/python3 /usr/local/libexec/teamup-backup/dispatch_backup.py /etc/teamup-backup/sources.json"`. Give the dedicated account one exact sudo rule per source and validate the file with `visudo -cf` before installation. These are the only sudo rules the dedicated backup SSH account needs.

   ```sudoers
   teamup-backup ALL=(teamup-primary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/primary.sqlite3
   teamup-backup ALL=(teamup-secondary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/secondary.sqlite3
   ```

### Install the receiver

Install `pull_backup.py` and `restore_backup.py` with `snapshot_sqlite.py` in `~/.local/lib/teamup-backup`. Install the `deploy/backup/` units in `~/.config/systemd/user/`. The receiver's private SSH configuration should pin the verified source host key, use the dedicated identity, and set `IdentitiesOnly yes`, `RequestTTY no`, and `LogLevel ERROR`. Store configuration and snapshots outside application and CI working directories. Use a dedicated receiver account where possible. If the receiver shares a host or OS login with build tooling, verify that build processes run in a separate filesystem namespace and cannot see its real home or production backups. Processes running unsandboxed under the receiver’s account can read its files.

In the receiver’s private `ssh_config`, map a local alias to your source host. Replace `teamup-source.example.invalid` with your own SSH hostname and pin the source host key under the chosen alias in `known_hosts`.

```sshconfig
Host teamup-backup-source
    HostName teamup-source.example.invalid
    User teamup-backup
    HostKeyAlias teamup-backup-source
    UserKnownHostsFile /home/receiver/.config/teamup-backup/known_hosts
    IdentityFile /home/receiver/.config/teamup-backup/source_ed25519
    StrictHostKeyChecking yes
    IdentitiesOnly yes
    RequestTTY no
    LogLevel ERROR
```

Create the local backup directory with mode `0700` and `~/.config/teamup-backup/receiver.env` with mode `0600`. Set `TEAMUP_BACKUP_HOST` to the alias defined in `ssh_config`. The sample paths and source labels below correspond to the example deployment.

```ini
TEAMUP_BACKUP_ROOT=/home/receiver/teamup-backups
TEAMUP_BACKUP_SSH_CONFIG=/home/receiver/.config/teamup-backup/ssh_config
TEAMUP_BACKUP_HOST=teamup-backup-source
TEAMUP_BACKUP_SOURCES="--source primary --source secondary"
```

Have an administrator enable lingering for the receiver account so its timers start at boot and keep running after logout.

```sh
sudo loginctl enable-linger receiver
```

Before enabling the services, inspect the resolved SSH settings with `ssh -G -F ~/.config/teamup-backup/ssh_config teamup-backup-source`. Confirm the source hostname and backup directory match your deployment. Then run the following commands as the receiver account. The first check must print `yes`.

```sh
loginctl show-user "$USER" --property=Linger --value
systemctl --user daemon-reload
systemctl --user start teamup-backup.service
systemctl --user start teamup-backup-check.service teamup-backup-verify.service
systemctl --user enable --now teamup-backup.timer teamup-backup-check.timer teamup-backup-verify.timer
systemctl --user list-timers 'teamup-backup*'
```

The 15-minute check verifies the latest manifest, age, and snapshot sizes. The daily check hashes the latest generation again. Review the receiver’s systemd journal for failed transfers, retention errors, stale copies, and checksum failures.

The source capture budgets 120 seconds per database for the online copy and SQLite validation. To increase it, set the source’s `timeout_seconds` integer in `sources.json` and add the matching `--timeout-seconds N` to that source’s exact sudo rule. The receiver uses a 180-second SSH deadline per source. Set `TEAMUP_BACKUP_SSH_TIMEOUT_SECONDS` in `receiver.env` to a value that leaves time for capture and transfer. Adjust the pull service’s `TimeoutStartSec` to cover all sources and local publication. Both the standalone snapshot and restore commands accept `--timeout-seconds` for SQLite copy and validation.

### Restore a stored generation

Use `manifest.json` from the selected generation to choose the source file and checksum. Restore into a new private directory, then follow the isolated application checks above.

```sh
python3 "$HOME/.local/lib/teamup-backup/restore_backup.py" \
  --snapshot /path/to/generation/primary.sqlite3 \
  --sha256 "$SNAPSHOT_SHA256" \
  --destination /path/to/private-restore/teamup.db
```

### Reconcile surviving decisions before promotion (#316)

Run `teamup-server` with `--reconciliation-ledger /path/to/reconciliation.jsonl` stored outside the SQLite database file so minimal, non-content security decisions (private-room closures and their original 24-hour deadlines, account disables, membership revocations, invitation finalizations, and credential revocations) survive database replacement. Each entry is scoped to the database's `deployment_id`, sequentially numbered, SHA-256 verified, and fsynced.

Use a regular file on a trusted local filesystem with reliable locking. All processes sharing a ledger must use the same deployment and locking protocol. Stop all writers before upgrade, restore, promotion or file replacement. Never rotate the file while it is open. Network shares and writers that bypass the lock are unsupported.

Each append verifies the ledger and assigns its next sequence under one exclusive file lock. Readers cooperate using the same lock protocol. POSIX uses `flock` and requires directory sync support and readable parent directories through the filesystem root on each writer instance’s first append, including after an upgrade to an existing ledger. A directory sync failure prevents that append and forces a retry on the next attempt. Windows uses an exclusive byte-range lock even for readers and fails on lock timeout. Windows flushes the file but has no portable directory flush.

Verifying the full prefix costs O(n) per append for n bytes of ledger history. Live decisions can hold the SQLite write transaction while acquiring the ledger lock and verifying and syncing the file. Restore reads the ledger and releases its lock before beginning the SQLite write transaction. Never wait for SQLite while holding the ledger lock. The two stores commit separately. A later database rollback can leave a durable security decision ahead of SQLite.

Append requires a supported decision kind, a string timestamp and a JSON object with string keys at every nesting level. Values must round-trip through JSON unchanged, including finite numbers. Invalid input raises a validation error before writing a record. The writer verifies the exact serialized record before appending it and returns the parsed snapshot.

Each record must end in a newline. Short writes are completed under lock. A write or sync error fails the operation. A complete entry can survive a failed sync, so stop writers and verify the ledger before retrying. A partial or unterminated entry blocks further appends and promotion. Recover from a verified complete ledger without discarding any surviving security decisions.

The #401 regression suite passed on macOS arm64 with Python 3.13.13. It exercises competing writers, blocked readers, short writes, failed sync and recovery from incomplete records. Native Windows remains unverified. Reproduce from a synced checkout with

```sh
uv run --no-sync pytest -q tests/client/shared/core tests/server/src/teamup_server/test_restore_reconciliation.py tests/test_boundaries.py
```

Before promoting any restored snapshot to live traffic, reconcile the isolated working copy against the surviving ledger:

```sh
teamup-server reconcile-restore \
  --db /path/to/private-restore/teamup.db \
  --ledger /path/to/reconciliation.jsonl
```

Promotion is blocked (nonzero exit) if the ledger is missing, unreadable, truncated, corrupted, or belongs to a different deployment. A valid run applies all post-snapshot decisions idempotently, preserves original private-room expiry deadlines, purges expired private rooms, denies revoked accounts/memberships/invitations, rotates the sync generation, invalidates stale command receipts, and records a durable reconciliation attestation.

A private closure in the verified ledger takes precedence over a public room in an older snapshot with the same ID. Reconciliation applies private admission and the original closure and production expiry times, including the deadline in the closure notice. Replaying the decision cannot reopen the room or extend that deadline. Each private room has its own closure record. For recoverable closures the ledger stores the trusted account IDs at closure. If an older record omits them and the snapshot was still active, the restored room stays closed without revival authority.

The backup and restore commands run outside TeamUp Server and Client. Deploy them independently of application releases.
