# TeamUp Server backup and recovery

[简体中文](server-backup.zh-CN.md)

> POSIX hosts only until #492: the ops tooling (backup, restore, server update) checks ownership with POSIX-only `os.geteuid()`, so it does not run on Windows.

## Windows host (#492)

Status: contract proposed; the code, the Windows server-startup refusal and the
Windows migration cell land together. Until then the banner above stays
accurate.

A Windows host runs `teamup-server` and the snapshot/restore tools under the
service account that owns the data directory. POSIX owner and mode checks stay
exactly as they are. Windows uses the equivalent ACL rule:

- **Owner.** The data directory and the database file must be owned by the
  service account that runs the Server.
- **DACL.** Only that account and `LocalSystem` may hold an allow ACE.
  Ordinary allow grants to `Administrators`, `Users`, `Authenticated Users`,
  `Everyone` or any other account or group are refused, even though an
  administrator can take ownership: privileged takeover is not the same as an
  existing grant to read private data.
- **Inheritance.** Unsafe inherited allow ACEs are refused, including
  inheritance that would reach files created later. Create the directory with
  inheritance disabled and grant only the service account and `LocalSystem`.
- **Fail closed.** A missing, null, unreadable or unsupported DACL, an
  unsupported permission, or an API failure is a refusal. The tool never skips
  the check.
- **Links and sidecars.** A reparse point (junction or symbolic link) at the
  data directory or database is refused. SQLite sidecars are checked like the
  database.
- **Where it runs.** The same check applies before the Server opens SQLite,
  before a snapshot is published, before a restore publishes a new file, and before
  the maintenance-notice store is opened.

Operators create a fresh, empty directory like this, replacing the account,
and must stop on any command error. Do this before any TeamUp data exists; do
not reuse a directory that already contains data. See the
[`icacls` reference](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/icacls).

```powershell
$ErrorActionPreference = "Stop"
$account = "CONTOSO\teamup"
$dir = "C:\ProgramData\TeamUp"
New-Item -ItemType Directory $dir
# Grant the two entries first, while the operator still has permission to edit
# the ACL; then remove inheritance and transfer ownership.
icacls $dir /grant:r "${account}:(OI)(CI)F" "NT AUTHORITY\SYSTEM:(OI)(CI)F"
if ($LASTEXITCODE -ne 0) { throw "icacls grant failed" }
icacls $dir /inheritance:r
if ($LASTEXITCODE -ne 0) { throw "icacls inheritance failed" }
icacls $dir /setowner $account
if ($LASTEXITCODE -ne 0) { throw "icacls setowner failed" }
```

Then open a new session as the service account, repeat `$dir` and
`$ErrorActionPreference = "Stop"` there, and verify a freshly generated child
without `-Force`:

```powershell
$ErrorActionPreference = "Stop"
$dir = "C:\ProgramData\TeamUp"
$child = Join-Path $dir ("probe-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType File $child
(Get-Acl $dir).Owner
(Get-Acl $child).Owner
icacls $child
if ($LASTEXITCODE -ne 0) { throw "icacls check failed" }
Remove-Item $child
```

Both owner values must be the service account. The child's allow entries must
be only the service account and `LocalSystem`; an inherited `Users` or
`Administrators` entry is a setup failure. `icacls` output alone does not show
the child owner, so check `(Get-Acl $child).Owner` too. This sequence was syntax-checked on Windows with a normal account; run it as
the service account on the target host and verify the probe before
provisioning. The service-account steps require the operator's privileges.

### Compatibility change: Windows startup refusal

The Server refuses to start when the data directory is not private. That is a
new refusal on Windows and a documented compatibility change: an existing
Windows deployment with a permissive directory must fix the ACL before
upgrading. POSIX startup behavior is unchanged. The error names the path and
the failing rule.

**Snapshot, restore and migration.** `snapshot_sqlite.py`,
`restore_backup.py` and the Native migration cell use the shared check. The
Windows publish path stages a private temporary file in the destination
directory, verifies it, then publishes atomically without replacement, using a
no-overwrite operation that does not follow a reparse point. The POSIX
directory-FD and link path stays as it is. An existing destination, a
concurrent creator, a sidecar conflict or an interrupted write fails with the
original files intact and no partial destination. The Linux receiver,
scheduled off-host backups and the server update service remain POSIX-only in
v1; a Windows host does not run them.

The remaining POSIX dependencies are explicit and stay unsupported on Windows
until separately decided: `snapshot_sqlite.py` directory FDs and `os.link`,
`pull_backup.py` `fcntl` locking and `O_NOFOLLOW`, and the AF_UNIX transport
in `admin_updates/runner.py` and `scripts/ops/server_update/worker.py`. `pull_backup.py`, `dispatch_backup.py` and the
receiver timer are not installed on Windows.

**Tests.** A private directory starts and serves a loopback request; an
inherited `Users` or `Administrators` ACE refuses startup with the typed error.
The helper is tested for owner match and mismatch, inherited ACE, an explicit
`Administrators` grant, `LocalSystem`, a missing or unreadable DACL, a reparse
point and a sidecar. Snapshot and restore round-trip on Windows, and a failed
check leaves no destination. The Native `migration` parity cell runs on
Windows. The existing POSIX suite runs unchanged.

Backups are opt-in operational tooling. TeamUp Server, Client, and MCP can be installed and upgraded independently of the backup job. Collaboration owns application access to the live database, which stays on the source host. A backup is a read-only snapshot taken through SQLite’s online backup API under the OS identity that owns the database.

## Take a snapshot

Run the command on the database host as the database owner. Use a private directory for staging. The production capture stages in RAM. The destination parent must already exist, belong to the current OS user, and deny access to group and other users.

```sh
install -d -m 700 "$HOME/teamup-backup-staging"
python3 scripts/ops/snapshot_sqlite.py \
  /path/to/live/teamup.db \
  "$HOME/teamup-backup-staging/teamup-20261126T081500Z.sqlite3"
```

Use a new destination path for each run. The command captures committed writes even when they still reside in the WAL. The live database keeps its journal mode. The command creates a standalone destination with mode `0600`. Success means SQLite's integrity and foreign-key checks passed and the destination was published. An existing destination or SQLite sidecar is an error and stays intact. If capture or validation fails, the command returns a nonzero exit code and publishes no snapshot. Take another snapshot at a fresh path if a run fails.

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
