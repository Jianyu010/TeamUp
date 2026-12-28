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
  Another location works when every parent folder is owned by your own
  account, `SYSTEM`, `Administrators` or `TrustedInstaller`, and gives no
  other account a right to change it. The root of the drive is checked too
  ([#767](https://github.com/Jianyu010/TeamUp/issues/767)), by a rule of its
  own: its owner must be one of those accounts, and no other account may hold
  "delete subfolders and files", "change permissions" or "take ownership" on
  it. Other accounts may add folders to a drive root, as Windows allows by
  default. This applies to a drive letter that names a local volume; a
  `subst` letter for a folder, a mapped network drive or a `\\server\share` path is held to
  the stricter rule for a parent folder. So is a path without a drive letter,
  such as `\TeamUp`, or in the `\\?\` form: write the path in full, starting
  with the drive letter. A local volume that is not registered with the
  Windows Mount Manager, as some disk drivers create, is held to the stricter
  rule or refused.
  **Upgrade note:** earlier versions never looked at the drive root. A Server
  whose folder is on a drive that fails this rule, for example a root owned
  by `NETWORK SERVICE`, now refuses to start with `private_path_acl_unsafe`;
  nothing is deleted or changed. Run `verify` on the Server's folder to see
  the folder and the account that refuse. `icacls D:\` shows the entries of the
  drive root, with the three rights as `DC`, `WDAC` and `WO`, and full control,
  which includes them, as `F`. `(Get-Acl D:\).Owner` shows its owner; this
  works in PowerShell only. The remedies, safest first:
  1. **Move the Server's folder** to a location that passes, such as
     `%LOCALAPPDATA%\TeamUp-Server`, by the steps under "Existing deployment"
     below. Nothing changes for other programs. This is not possible yet with
     a recorded `artifact_path`.
  2. **Change the owner of the drive root**, when the owner is what is refused.
     From an elevated prompt run `icacls D:\ /setowner *S-1-5-32-544`, which
     gives the root to Administrators. If that is denied, run
     `takeown /F D:\ /A`.
  3. **Remove an entry from the drive root**, only when an entry is what is
     refused and you cannot move the folder. Removing it takes away every
     grant that account has on the root, also from existing files and folders
     that inherit it, so other programs on the drive can lose access. If it is
     the only entry, such as Everyone with full control, `icacls` refuses to
     remove it, because nobody could open the drive afterwards. So grant trusted access first, from an elevated prompt,
     and stop if a command fails:
     `icacls D:\ /grant "*S-1-5-18:(OI)(CI)F"` (SYSTEM),
     `icacls D:\ /grant "*S-1-5-32-544:(OI)(CI)F"` (Administrators), and
     `icacls D:\ /grant "*<SID of the Server's account>:(OI)(CI)RX"`, because
     the Server runs unelevated and must be able to read the root. This last
     grant is inherited by what is on the drive, and you need it only when no
     remaining entry, such as read access for Users, already lets that account
     read the root. `whoami /user`, run as that account, prints its SID. Then run
     `icacls D:\ /remove:g "*<refused SID>"`.

  Steps 2 and 3 are written for a drive root only. When another parent folder
  is refused, move the Server's folder, or change that folder's owner as
  described below; an entry it inherits cannot be removed there while the folder inherits.
  Accounts are written as SIDs because their names differ between language
  editions of Windows. `icacls` needs a `*` in front of a SID, also in front of
  one that `verify` printed.
  If the message says that a root was not recognised as a local volume, do not
  change its permissions; write the path with the drive letter of the volume.

  A parent that names Domain Admins or another account directly is refused.
  Inspect the entries with `icacls <parent>` and the owner with
  `(Get-Acl <parent>).Owner` in PowerShell; `icacls` does not show the owner.
  When `provision` or `verify` refuses a parent, the message names the folder
  and the account. When the Server refuses to start and prints only a category
  such as `private_path_acl_unsafe`, run `teamup-server verify --path <root>`
  to see the cause; `<root>` is the Server's folder, not the drive root.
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
  `rotate-sync-generation`, `reconcile-restore`, `repair-ledger` and `maintenance-notice` verify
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

Use a new destination path for each run. The command captures committed writes even when they still reside in the WAL. It copies the database, which a Server always keeps in WAL mode, as it was at the moment the copy began. A busy Server therefore does not make it start over, and the Server can write meanwhile. If the Server's regular checkpoint falls into that time, the Server can log `A WAL checkpoint moved X of Y frames`. That is harmless: a later checkpoint moves the rest. The live database keeps its journal mode. The command creates a standalone destination with mode `0600`. Success means SQLite's integrity and foreign-key checks passed and the destination was published. An existing destination or SQLite sidecar is an error and stays intact. So is one that the command cannot look at: only a definite "not found" counts as absent ([#844](https://github.com/Jianyu010/TeamUp/issues/844)). A destination name is therefore also refused when it is so long that adding `-journal` exceeds what the file system allows. If capture or validation fails before publication, the command returns a nonzero exit code and publishes no snapshot. If publication succeeded but the destination cannot be re-verified, it reports published-but-unconfirmed, retains the destination, and forbids automatic retry; inspect it before choosing a fresh path.

For a [personal Server](personal-server.md#storage), snapshot only `teamup.db` in its data directory. Do not copy `owner.key`: a restored database gets a new key at its next start.

A personal Server keeps no reconciliation ledger, so its restore does not need `reconcile-restore`:

1. Stop the TeamUp Client.
2. Move the live database `teamup.db` out of the data directory into a new private directory, and each sidecar with it: `teamup.db-wal`, `teamup.db-shm` and `teamup.db-journal`, if they are there. After a crash or a power cut the first two are. **Never put the snapshot beside an old `teamup.db-wal` or `teamup.db-journal`:** SQLite would apply their content to it without an error, `PRAGMA integrity_check` can still say `ok`, and the database would not be the snapshot.
3. Copy the snapshot to `teamup.db` in the data directory, with mode `0600`, and start the Client again.

Every open room continues with the time that it had left when the snapshot was made, because the [time since then](room-archive.md#time-without-the-server) does not count. What was closed, removed or deleted after the snapshot is back as it was then, including a closed private room's content for the rest of its 24 hours.

Treat the snapshot as production data. It includes private conversations and authentication records. Restrict access to recovery operators. Transfer snapshots only over the authenticated SSH connection to the backup host.

## Verify a restore

1. Copy the snapshot into a private staging directory in the isolated recovery environment. Verify the recorded checksum and run `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on the restored file. Expect `ok` and zero foreign-key violations.
2. Make a disposable working copy and start the matching TeamUp Server on loopback with an isolated runtime configuration. Use an authorized recovery identity to verify representative room and task history through the TeamUp API.
3. Record the recovery point and time needed to recover. Keep the original backup for further attempts. Review credentials, retention, and pending delivery state before reopening a restored service to clients.

When a restore publishes a new database file, TeamUp detects the file change at startup and rotates the room synchronization generation. If you restore data in place while preserving the file identity, run `teamup-server rotate-sync-generation --db /path/to/teamup.sqlite3` while the Server is stopped and before reconnecting any Client. Previous-generation cursors and durable commands then require recovery through the room sync contract. A restore to a point before a private-room share redemption drops the admitted member and revokes the share, with no notice to that member; review affected memberships after promotion.

Off-host storage, hourly scheduling, and alerting are tracked in [issue #88](https://github.com/Jianyu010/TeamUp/issues/88).

## Damaged WAL header (#554)

SQLite keeps recent commits in the `-wal` file beside the database until a checkpoint copies them into the main file. An idle Server can hold committed data there for a long time. If the first 32 bytes of that file (the WAL header) fail SQLite's own checks, SQLite reports no error: it treats the whole WAL as empty, serves the main file alone and deletes the WAL when the last connection closes. From that close on, the commits that were only in the WAL cannot be recovered.

Collaboration, which owns the database, therefore inspects the WAL once each time it is constructed, before its first SQLite open, on every platform. This covers `teamup-server` and the `accounts`, `rotate-sync-generation` and `reconcile-restore` commands. `repair-ledger` does the same inspection before it opens the database.

**When the open is refused.** The command fails with the category `database_wal_header_damaged` when all of these hold:

- the main database file is not empty and the WAL holds at least one whole frame;
- the header fails a check that makes SQLite discard the WAL: the magic number, the page size, or the header checksum, which also covers the format version, the checkpoint sequence and both salts;
- no other connection serves frames from the WAL;
- the frames that follow the header hold a commit that the main file lacks. Frames count from the first one for as long as each carries the first frame's salts and continues its checksum, up to the last commit frame. Each page they commit, up to the committed database size, is compared with the same page of the main file.

When no other connection serves frames from the WAL, which is the case in the look that ends in a `database_wal_header_damaged` refusal, the inspection writes nothing to the main file or the WAL (for the one exception, a main file emptied under the inspection, see "A main file replaced during the inspection" below). Beside a live connection its passive checkpoint is an ordinary one: it may copy committed WAL frames into the main file, as the live connection would do anyway, and it never truncates or deletes the WAL. A refusal prints no path and exits with code 2 from the command line. The inspection may create or rewrite the `-shm` file, which SQLite rebuilds from the other two.

**A WAL without its main file.** A main file that is absent or empty beside a `-wal` file that is not empty is refused with `database_uninitialized_with_wal`, whatever the WAL's header says. SQLite would delete that WAL and TeamUp would create a new, empty deployment in its place. Both files stay as they are. Under the Windows storage guard two refusals come earlier, whether or not a WAL exists: a main file that is absent when the open may not create it is `private_path_database_missing`, and an existing zero-length main file is `private_path_database_uninitialized`. Every other open, with or without the guard, gets `database_uninitialized_with_wal`. The same holds if the main file disappears while the inspection runs and the WAL is still there. A new database still starts: no main file or an empty one, with no WAL or an empty one, is not refused, and SQLite itself never leaves an empty main file beside a non-empty WAL while it creates a database.

**A main file replaced during the inspection.** To count frames the inspection uses a SQLite connection, and SQLite deletes the WAL of a main file it finds empty. If another process empties, removes or exchanges the main file while the inspection runs, the WAL can therefore be gone when the inspection looks again; any SQLite program opening the path at that moment would do the same. The inspection does not ask SQLite about a main file it sees empty, which leaves only the instant between that look and SQLite's own. A vanished WAL is taken for a live connection's clean last close only when the main file is still the same file and not empty. The inspection looks at the main file on both sides of each look at the WAL, so a main file that changes in between is treated in the same way, even if the WAL was already gone when the inspection first looked for it. What is remembered is replaced once another file has stood beside a WAL with bytes in it for a whole look, so a main file exchanged before that look, with the WAL removed after it, goes ahead; that is the same outcome as an exchange made just before the inspection starts. An absent or empty main file is never remembered, so a database that another process is creating at that moment is not refused. This holds beside a leftover WAL too: when the main file is absent or empty beside a WAL with bytes in it, which a start otherwise refuses as `database_uninitialized_with_wal`, and another process creates a database at that path during the inspection, that process's SQLite removes the WAL and the start goes ahead on the new database. The inspection itself never removes that WAL, the result is the same as if the other process had run just before the start, and it cannot be told from a legitimate creation. "The same file" means the same device and inode number. Two changes therefore cannot be told from a clean close, and the start then goes ahead without the WAL's contents: a main file truncated and rewritten in place within that instant, and, on filesystems that reuse inode numbers (ext4, for example), one unlinked and recreated with the same number. They cannot be separated because a real clean close also rewrites the main file, so neither its size nor its modification time may be required to stay the same. Both are the in-place copy that is not supported. A third change has the same result: the main file is moved away, an empty placeholder stands at the path at the moment SQLite itself looks, and the original is moved back. The WAL is then gone and the main file is the one first seen, so the start goes ahead without the WAL's contents. Where the filesystem reports no file index (Windows on some volumes), the identity is only "not empty": an emptied or absent main file is still caught, an exchanged one is not. In every other case the open is refused with `database_replaced_during_inspection`: the WAL is already lost, nothing is initialized in its place by this start, and recovery is from a snapshot taken before the incident. After this refusal the next start sees whichever main file is at the path, with no WAL: an empty one, none, or the file that was exchanged in. Where the Windows storage guard does not apply, an empty or missing main file is a new database. An exchanged file is opened as it is: an older TeamUp database is served as if nothing had happened, and another SQLite database gets TeamUp's tables added to it. So before starting again, stop whatever writes to the path and check which file is there. Copying a file over the database path in place is not supported at any time. To replace a database, stop the Server and restore into a new directory with `restore_backup.py` ([Restore a stored generation](#restore-a-stored-generation)).

**When the inspection cannot finish.** If the header fails its checks and SQLite or the operating system then fails during the inspection, nothing is known, so the open is refused in the same way. The category is `database_busy` when SQLite reports the database busy or locked, when the checkpoint lock stays taken for about five seconds, or when the files change under the inspection three times in a row, and `database_unreadable` for any other failure, such as a main file that is not a database, a WAL that cannot be read, or a directory that cannot take the `-shm` file. Under the Windows storage guard these keep their existing names, `private_path_database_busy` and `private_path_database_unreadable`. A WAL file that exists but cannot be opened is `database_unreadable` too. One failure does not stop the inspection: if SQLite finds the main file corrupt, as after an interrupted checkpoint, no frames are served and the comparison with the WAL decides, so that case is reported as `database_wal_header_damaged`.

**When the open goes ahead.** A bad header alone is not damage. SQLite rewrites the header in place each time it restarts the WAL after a complete checkpoint, and a power loss during that write leaves a header that fails its checksum. By then every frame in the file is already in the main file, so discarding the WAL loses nothing, and a refusal would stop a healthy database. The open goes ahead when:

- the WAL is absent, empty or shorter than one frame, or its header passes;
- the header fails but every committed page behind it is already in the main file, as after an interrupted restart;
- another connection serves frames from the WAL. SQLite then reads the WAL through that connection's shared index and not through the header. To find out, the inspection opens the database and runs one passive checkpoint, which reports how many frames SQLite serves. Without a live connection SQLite counts none and the checkpoint moves nothing. Beside a live connection it is an ordinary checkpoint. Only a count above zero is taken as a live connection. A checkpoint that reports busy gives no count and proves nothing, because another inspection running at the same moment holds the same lock; the inspection then waits and asks again. The inspecting connection never checkpoints or deletes the WAL when it closes;
- the header is readable again when the comparison ends, because a writer was rewriting it.

**Limits.** The check finds header damage only.

- Damage to a frame after a readable header looks to SQLite, and to this check, like the unfinished tail of an interrupted write. That frame and every later one are dropped without an error.
- A WAL that is missing, or that was replaced by an older one with a readable header, cannot be detected.
- The first frame's checksum depends on the header, so with a damaged header it cannot be verified and is taken as written. Damage that also reaches the first frame, or a later one, shortens the run of frames that is compared. The result is then a refusal or an open, and neither proves what the WAL held.
- A header that passes its checks but does not belong to the frames behind it, because their salts differ, makes SQLite discard those frames too. That is also the normal state after a WAL restart, so the open goes ahead. A header rebuilt or replaced in this way is not detected.
- The go-ahead beside a live connection relies on that connection staying until this open. If it ends without a checkpoint in the instant between the inspection and the open, because it crashed or was read-only, this open is the first one and SQLite uses the header.
- Beside a live connection that has just restarted its WAL, a header damaged before that connection's first commit reaches the shared index is refused although the connection is alive. The refusal is transient: once the commit is in the index the open goes ahead.
- A WAL cut down to fewer than 32 bytes has lost its frames. Nothing is left to compare, so it opens like an empty one.
- A header with a valid checksum and an unknown format version is left to SQLite, which refuses to open it with its own error.
- Only Collaboration runs the check. `snapshot_sqlite.py`, the `sqlite3` shell and any other SQLite program still treat a WAL with a bad header as empty. A snapshot then leaves those commits out without an error, and a program that opens the database for writing deletes the WAL when it closes.
- The normal path reads 32 bytes. With an unreadable header, the inspection reads both files one page at a time and keeps one small entry per WAL frame, so its memory does not grow with the database. It checksums every frame, which takes time in proportion to the size of the WAL. On POSIX it keeps one descriptor open until the process exits for each distinct main file it had to read (a file replaced at the same path counts again), because closing it would drop the locks of every SQLite connection in the process.
- A database is refused only as long as the files stay as they are. If the storage that damaged the header keeps changing them, the result can change too.

**Recovery.** TeamUp never repairs the WAL, never deletes it on its own account (the one way SQLite can remove it during the inspection is described above) and never chooses for you.

1. Keep the Server stopped. Do not open the database with the `sqlite3` shell, a snapshot command or any other tool.
2. Copy the main file and the `-wal` file together into a new private directory. Leave the `-shm` file behind. Keep the originals unchanged and work only on copies.
3. Choose what to serve, and verify it as in [Verify a restore](#verify-a-restore) before any Client reconnects:
   - **The latest verified snapshot taken before the incident.** Restore it as usual. Writes made after the snapshot are lost. A snapshot taken after the header was damaged is not usable: the snapshot command still treats such a WAL as empty, leaves those commits out and reports success ([#755](https://github.com/Jianyu010/TeamUp/issues/755)). So do not snapshot the pair while it is under suspicion. Stop scheduled pulls on the receiver with `systemctl --user stop teamup-backup.timer` until the incident is closed, and choose a generation whose `manifest.json` predates the first refusal.
   - **The main file alone.** In a second copy of the pair, move the `-wal` file out of the directory without deleting it. The main file then opens without the commits that were only in the WAL. It may also be inconsistent: a checkpoint that was interrupted leaves a mix of old and new pages that only the WAL could complete. `PRAGMA integrity_check` and `PRAGMA foreign_key_check` must pass on this copy. If either fails, do not serve it; fall back to the snapshot. If both pass, treat this as a restore to an earlier point: rotate the sync generation as that section describes, and [reconcile against the ledger](#reconcile-surviving-decisions-before-promotion-316) before promotion.
   - **Header repair.** TeamUp ships no repair tool. The frames may still be intact, so keep the original pair for a specialist if the lost commits matter.
4. Find out what damaged the file before the storage is trusted again.

## A database file that cannot be read (#781)

After the WAL inspection, Collaboration opens the database and brings its schema up to date. A SQLite failure in that first open is refused with a category as well, on every platform and for the same commands: `teamup-server` and the `accounts`, `rotate-sync-generation` and `reconcile-restore` commands. The refusal prints the category and no path, and exits with code 2 from the command line. The categories are the two that the WAL inspection already uses, and `database_full`. The category follows SQLite's result code and not its message, wherever in that open the failure is raised, a schema migration included: a damaged page is usually met there. Any other failure of a migration, such as an SQL error or an error that does not come from SQLite, is not a refusal and keeps its own error.

- `database_unreadable`: SQLite cannot open the main file or its `-wal`, `-shm` or `-journal` file, reports an I/O error on one of them, or finds that the main file is not a database or that it is corrupt (SQLite's "unable to open database file", "file is not a database" and "database disk image is malformed"). So the category covers two different situations. In one the database is damaged or is not a database: a text file at the database path, a database cut short, a file filled with zeros, a damaged page that the start reads. In the other the database may be healthy and SQLite is only kept from it: a directory, or anything else that is not a regular file, at the path, which is refused before SQLite is asked; a main file or a `-wal`, `-shm` or `-journal` file that the Server's account may not open, such as a `-shm` file left by a `sqlite3` shell that another account ran, or a leftover `-journal` file in a directory that the account may not write.
- `database_busy`: SQLite still reports the database busy or locked after its own lock wait of about five seconds, because another process holds the write lock. This refusal is transient: start again once that process has finished.
- `database_full`: SQLite reports that the disk is full, for example while it updates the schema. The database is not damaged. Free some space and start again. On a full disk SQLite can also fail to open the database at all, which is `database_unreadable`.

Under the Windows storage guard the first two keep their existing names, `private_path_database_unreadable` and `private_path_database_busy`.

TeamUp never repairs or deletes the file, and its own changes are rolled back: nothing of TeamUp's is committed by a refused start. A main file that SQLite does not accept as a database is not written, and stays byte for byte as it was, unless a `-wal` file with committed frames is beside it. SQLite can then read the database header from the WAL instead of the main file, and the checkpoint described below applies to that file as well: pages from the WAL are written over it, and the WAL is deleted.

SQLite's own recovery can still run during the refused open, as it does for every program that opens the path, whenever SQLite can read a database header, from the main file or from the WAL. So the files can differ from what they were before the start:

- A `-wal` file that holds committed frames can be checkpointed when the refused connection closes. Its commits are then copied into the main file, which changes and can grow, and the `-wal` and `-shm` files are deleted. The checkpoint removes no commit that SQLite could read: unlike the damaged header above, a WAL that is gone after this refusal was merged, not discarded. One limit of that section holds here as at any other open: a frame damaged after a readable header ends the WAL for SQLite, so that frame and every later one are dropped without an error.
- A rollback journal left by an interrupted writer is played back into the main file, which undoes that writer's unfinished transaction, as SQLite does at any open. If the journal cannot be deleted afterwards, it stays.
- A database that had been switched out of WAL mode is switched back before the failure, which rewrites the journal mode and the change counters in its header.
- The `-shm` file can be created or rewritten in every case, also beside a main file that is not a database. SQLite rebuilds it from the other files. Under the Windows storage guard the read-only inspection can leave a zero-byte `-wal` file and a `-shm` file beside the database.

**Limits.**

- Only what the start reads is checked. Damage in a page that the start does not read is not found: the Server starts, and the failure appears later in the operation that reads that page. `PRAGMA integrity_check` on a copy is the full check ([Verify a restore](#verify-a-restore)).
- A valid SQLite database that is not TeamUp's is not refused where the Windows storage guard does not apply: it is opened and gets TeamUp's tables added to it, as described under "A main file replaced during the inspection". Whether to refuse it on every platform is an open design question ([#781](https://github.com/Jianyu010/TeamUp/issues/781)).
- Other failures have no category yet and end the command with the underlying error: a database file or directory that cannot be written (SQLite's "attempt to write a readonly database"), and a `--db` path whose directory does not exist.

**Recovery from `database_unreadable`.** Restoring a snapshot is the last step, not the first: the refusal alone does not say that data is damaged.

1. Keep the Server stopped, and do not write anything to the path.
2. Check that `--db` names the file you mean. A wrong path that points at another file is the simplest cause, and then nothing is damaged.
3. Check the type, the owner and the permissions of the main file, of each `-wal`, `-shm` and `-journal` file beside it, and of the directory. The main file must be a regular file, and the Server's account must be able to read and write all of them and to create files in the directory. If something is wrong, correct it without changing any file's content and start again. Nothing is damaged in that case, and no restore is needed.
4. If the refusal stays, copy the main file, with every `-wal` and `-journal` file that is beside it now, into a new private directory. A `-wal` file that was there before the refused start may be gone, because SQLite merged it into the main file as described above; that is expected. Keep the originals unchanged and work only on copies.
5. Restore the latest verified snapshot into a new directory with `restore_backup.py` ([Restore a stored generation](#restore-a-stored-generation)), and verify it as in [Verify a restore](#verify-a-restore) before any Client reconnects. Writes made after the snapshot are lost. Copying a file over the database path in place is not supported.
6. Find out what damaged the file before the storage is trusted again.

## Scheduled off-host backups

Choose an independent Linux receiver with durable storage. The receiver starts each SSH connection to an operator-configured source and saves the resulting snapshots in its own local backup directory. The operator enables scheduled transfers by installing and starting the receiver timer. Each deployment supplies its own hosts, database paths, and SSH credentials in local configuration files kept out of Git.

Use a dedicated SSH key restricted to a server-side dispatcher. The dispatcher accepts only the exact configured source names, runs the associated capture command as that database's owner, and permits no shell, forwarding, or arbitrary paths. Each capture takes a standalone snapshot in a private RAM-backed directory. The SSH response carries the snapshot on stdout and one `TEAMUP_BACKUP_SHA256 <hex>` line on stderr. For a Server with a reconciliation ledger it also carries [a copy of the ledger](#backing-up-the-reconciliation-ledger-897): after the snapshot on stdout, with a second line on stderr. A nonzero exit invalidates the response.

The receiver verifies the snapshot digest for each source before publishing one timestamped generation and its receipt. A failed run leaves previous generations available. Use a timer to request the configured sources hourly, keep all generations for seven days and the latest generation for each UTC day through day 30, and check for staleness after two hours. Keep the receiver directory private and run the restore command in an isolated recovery environment. Database copies are stored as SQLite on the receiver, and ledger copies as JSON Lines.

### Install the source command

1. Install `snapshot_sqlite.py`, `capture_backup.py`, and `dispatch_backup.py` together in a root-owned directory such as `/usr/local/libexec/teamup-backup`. Create a dedicated SSH account with a locked password and an empty, root-owned home. Install only the backup receiver's public key for this account.
2. Put the allowed sources in a root-owned JSON file such as `/etc/teamup-backup/sources.json`. Each name maps to the existing database owner and configured database path. Replace the sample labels, owners, and paths with those from your own installation. `ledger` is the file that the Server gets with `--reconciliation-ledger`, or `"none"` if it runs without that option, and `teamup_server` is the command of the installed release ([details](#backing-up-the-reconciliation-ledger-897)).

   ```json
   {
     "primary": {
       "owner": "teamup-primary",
       "database": "/srv/example-teamup/primary.sqlite3",
       "ledger": "/srv/example-teamup/primary-reconciliation.jsonl",
       "teamup_server": "/srv/example-teamup/current/.venv/bin/teamup-server"
     },
     "secondary": {
       "owner": "teamup-secondary",
       "database": "/srv/example-teamup/secondary.sqlite3",
       "ledger": "none"
     }
   }
   ```

3. Prefix the receiver key in `authorized_keys` with `restrict,command="/usr/bin/python3 /usr/local/libexec/teamup-backup/dispatch_backup.py /etc/teamup-backup/sources.json"`. Give the dedicated account one exact sudo rule per source and validate the file with `visudo -cf` before installation. These are the only sudo rules the dedicated backup SSH account needs.

   ```sudoers
   teamup-backup ALL=(teamup-primary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/primary.sqlite3 --ledger /srv/example-teamup/primary-reconciliation.jsonl --teamup-server /srv/example-teamup/current/.venv/bin/teamup-server
   teamup-backup ALL=(teamup-secondary) NOPASSWD: NOSETENV: /usr/bin/python3 /usr/local/libexec/teamup-backup/capture_backup.py --source /srv/example-teamup/secondary.sqlite3 --ledger none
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

### Backing up the reconciliation ledger (#897)

A database copy does not hold the decisions made after it. If the Server runs with [`--reconciliation-ledger`](#reconcile-surviving-decisions-before-promotion-316), the scheduled backup therefore keeps a copy of the ledger with every database copy. For a Server that runs without a ledger nothing changes: the same files, manifest and SSH response as before.

**What a run does.** The capture first takes the database snapshot and only then copies the ledger, under the ledger's shared lock and in whole lines. A decision made between the two is in the ledger copy, and a restore applies it. Then the capture runs `teamup-server reconcile-restore` with both copies, on the snapshot in its private scratch directory. That is the restore test: the Server's own release decides whether the pair fits. The live database and the live ledger are only read.

The receiver stores the copy as `<source>.reconciliation.jsonl` with mode `0600` beside `<source>.sqlite3` and checks its SHA-256. The `ledger` entry of the source in `manifest.json` holds its name, digest and size, and such a manifest has `version` 2. Both files are in one generation directory, which is published with a single rename and deleted as a whole. An interrupted run publishes nothing.

**How the capture learns the ledger.**

1. The `ledger` setting of the source in `sources.json`: the absolute path of the ledger, or `"none"`.
2. The arguments of the running Server of that database, from `/proc`. Only processes of the database owner count.

If both give an answer, they must agree. If neither does, for example because the Server is stopped or was started in a way that the capture does not recognize, the source never assumes that there is no ledger. It sends `unknown`:

- With `teamup_server` set, the capture runs `reconcile-restore` on the snapshot with an empty ledger. That command refuses a database that has recorded a ledger with entries. The problem is then `needed`, and the job fails.
- If that test cannot run, the problem is `untested`, and the job fails too.
- Otherwise the job warns and succeeds. The manifest keeps `unknown`. Without `teamup_server` this is also the answer for a database with such decisions, because only the Server's release can tell. The test notices a [recorded head](#a-ledger-that-lost-entries-816), a hidden-room decision and a [recorded access decision](#record-access-decisions). A database that was only used with releases before the head shows the last two at most: there, a disabled account alone leaves no mark.
- If the generation before it had a ledger, the receiver reports `not_sent` instead, and the job fails. It goes on doing so until the source sends a ledger or says `"none"`.

So set `ledger` for every source. `"none"` also ends the warning. The [sample](#install-the-source-command) shows both.

`teamup_server` is the command of the installed release for the restore test. The capture runs no other program for this: what it finds in `/proc` only tells which ledger the running Server uses. A ledger without `teamup_server` is therefore `untested`, and the job fails. Each setting adds an argument to the capture command, so the exact sudo rule of the source must end with the same arguments in this order: `--timeout-seconds N`, `--ledger PATH`, `--teamup-server PATH`.

**If the ledger fails.** The database copy is still published, because it is better than none. The `pull` service then fails, and so do both check services, until a later generation is complete. The manifest and the message name the problem:

| Problem | Meaning | What to do |
| --- | --- | --- |
| `missing` | The ledger file does not exist. | The Server creates it with the first decision. For a new ledger, create an empty file as the Server's user with mode `0600`. If the ledger had decisions, find that file. |
| `unreadable` | The database owner cannot read it, it is not a regular file, or it stayed locked. | Correct the path or the rights. |
| `incomplete` | The last entry is cut off. The copy holds the whole lines before it. | The Server refuses new decisions in this state. Recover the ledger as described [below](#reconcile-surviving-decisions-before-promotion-316). |
| `not_copied` | The copy failed, for example because the source's scratch directory or the receiver's disk is full. The receiver publishes the database if there is room for that and the small manifest. | Free space. |
| `differs` | The setting and the running Server, or two running Servers, name different ledgers. The copy is the one that the running Server uses, if there is just one. | Correct `sources.json` or the service. |
| `refused` | `reconcile-restore` ran and said that the ledger is damaged, belongs to another deployment or lacks decisions of the database. | Restore the pair into a private directory as below. The command prints the reason. |
| `needed` | It is not known which ledger the Server uses, and `reconcile-restore` does not accept the database with an empty one, because the database shows that the deployment [has a ledger](#a-ledger-that-lost-entries-816). | Set `ledger` for the source. |
| `untested` | The restore test could not run or gave no verdict: `teamup_server` is not set, the command cannot run or failed for another reason, such as a full scratch directory, or the time was used up. | Set `teamup_server` for the source and check that the database owner can run it. Free space in the scratch directory, or raise `timeout_seconds` together with the receiver's SSH deadline. |
| `not_sent` | Earlier generations had a ledger and the source sends none now. | Set `ledger` for the source: the path, or `"none"` if the option was removed. |

The time limit of the source covers the snapshot, the transfer and the restore test together. Retention keeps an older generation of the same day if it has a complete ledger and the newer one does not.

**Installing.** Update the receiver first, then the source. A receiver from before this change rejects a response that says anything about a ledger, and its previous generations stay. A source from before this change sends no ledger and cannot say so. After both are updated, run one pull and look for the `ledger` entry in `manifest.json`.

**Restoring from both.** Use the two files and the two digests of one generation:

```sh
python3 "$HOME/.local/lib/teamup-backup/restore_backup.py" \
  --snapshot /path/to/generation/primary.sqlite3 \
  --sha256 "$SNAPSHOT_SHA256" \
  --destination /path/to/private-restore/teamup.db \
  --ledger /path/to/generation/primary.reconciliation.jsonl \
  --ledger-sha256 "$LEDGER_SHA256" \
  --ledger-destination /path/to/private-restore/reconciliation.jsonl
teamup-server reconcile-restore \
  --db /path/to/private-restore/teamup.db \
  --ledger /path/to/private-restore/reconciliation.jsonl
```

`restore_backup.py` checks both digests first and publishes the database last, so a restored database always has its ledger beside it. An interrupted run can leave the ledger alone, never the database alone. Start the Server only after `reconcile-restore` succeeded, with `--reconciliation-ledger` and the restored ledger. On Windows the ledger follows the same [storage privacy rules](#windows-host-492) as the database: both the stored copy and the destination directory must be private to your account.

If the live ledger survived, use it instead: it is newer. Restore the database alone and reconcile with the live file. The command then reminds you that the backup holds a ledger. Decisions made after the ledger copy are lost with the disk, as are database writes made after the snapshot.

### Reconcile surviving decisions before promotion (#316)

Run `teamup-server` with `--reconciliation-ledger /path/to/reconciliation.jsonl` stored outside the SQLite database file so minimal, non-content security decisions (private-room closures and their original 24-hour deadlines, account disables, membership revocations and invitation finalizations) survive database replacement. Password changes, revoked grants, ended bindings, retired members and rooms made private survive it only with [one more option](#what-a-restore-undoes-821). Each entry is scoped to the database's `deployment_id`, sequentially numbered, SHA-256 verified, and fsynced.

Use a regular file on a trusted local filesystem with reliable locking. All processes sharing a ledger must use the same deployment and locking protocol. Stop all writers before upgrade, restore, promotion or file replacement. Never rotate the file while it is open. Network shares and writers that bypass the lock are unsupported.

Each append verifies the ledger and assigns its next sequence under one exclusive file lock. Readers cooperate using the same lock protocol. POSIX uses `flock` and requires directory sync support and readable parent directories through the filesystem root on each writer instance’s first append, including after an upgrade to an existing ledger. A directory sync failure prevents that append and forces a retry on the next attempt. Windows uses an exclusive byte-range lock even for readers and fails on lock timeout. Windows flushes the file but has no portable directory flush.

Verifying the full prefix costs O(n) per append for n bytes of ledger history. Live decisions can hold the SQLite write transaction while acquiring the ledger lock and verifying and syncing the file. Restore and the start of the Server read the ledger and release its lock before beginning the SQLite write transaction. In that transaction they check that nobody recorded another decision in between. Never wait for SQLite while holding the ledger lock. The two stores commit separately. A later database rollback can leave a durable security decision ahead of SQLite.

Append requires a supported decision kind, a string timestamp and a JSON object with string keys at every nesting level. Values must round-trip through JSON unchanged, including finite numbers. Invalid input raises a validation error before writing a record. The writer verifies the exact serialized record before appending it and returns the parsed snapshot.

Each record must end in a newline. Short writes are completed under lock. A write or sync error, such as a full disk, fails the operation, and the writer cuts the ledger back to its earlier length before it releases the lock, so the decision can be tried again. If cutting back fails too, or the end of the file is not what this append wrote, the error names both problems: stop writers and verify the ledger before retrying. An interrupt that arrives after the sync, while the lock is released, keeps the complete entry although the operation fails. This is safe: the ledger is then ahead of the database, and a restore applies the decision. Trying the operation again adds a second entry for it. A process that is killed during an append can still leave a partial entry. A partial or unterminated entry blocks further appends, the start of the Server and promotion. The error names `teamup-server repair-ledger`, described next. For any other damage, recover from a verified complete ledger without discarding any surviving security decisions.

#### Repair an unterminated last line (#904)

A Server that is killed while it appends can leave a last line without its newline. Stop the Server and look at the line:

```sh
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl
```

This changes neither the ledger nor the database. It verifies every complete line, checks that the ledger holds each hidden-room decision that the database has applied and [every recorded head](#a-ledger-that-lost-entries-816), and shows the unterminated line with its position, size and SHA-256. Without such a line it says that there is nothing to do. It refuses any other damage. If entries are missing as well, a part of a line is not removed here; [a ledger that is lost for good](#a-ledger-that-is-lost-for-good-816) says what to do. It also refuses while a Server or another program has the database open.

What to do depends on the line, and the output says which case it is:

- **Only a part of a record: remove it.** After a kill or a power failure during an append, its decision was never committed. If the file was damaged later, for example by a failing disk or an incomplete copy, the line can be the rest of a committed decision; then use a complete copy of the ledger instead.
- **A complete record that lacks only its newline: finish it.** Its decision may have been committed. An extra entry only repeats a decision that was already taken, but a lost one can undo it. So `--remove` always refuses such a line.
- **A complete entry that this version does not know:** it was written by a newer version. This version neither removes nor finishes it. Install the newer version again and run its `repair-ledger`.

Pass the SHA-256 that was shown, to finish the line or to remove it:

```sh
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl --finish <sha256>
teamup-server repair-ledger --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl --remove <sha256>
```

`--finish` appends exactly the missing newline and syncs the file. `--remove` first saves the line in a new file beside the ledger, `<ledger>.removed-<position>-<start of the SHA-256>`, readable by the owner only. It never overwrites a file. Then it cuts exactly those bytes. On Windows the new file gets the access rules of the ledger's folder, so `--remove` refuses, and changes nothing, unless that folder is [private to your account](#windows-host-492). Both work under the ledger's lock. If the line is no longer the one that was shown, nothing is changed. Complete lines are never removed.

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

Before you put the reconciled copy in the place of the live database, stop the Server and move the live database away together with its `-wal`, `-shm` and `-journal`, [as for a personal Server](#take-a-snapshot). An old `-wal` or `-journal` would change the copy without an error.

Promotion is blocked (nonzero exit) if the ledger is missing, unreadable, corrupted, cut off in the middle of an entry, or belongs to a different deployment. Promotion is blocked as well when an index that [purging expired private rooms needs](room-archive.md#purge-in-bounded-batches-824) is missing and cannot be built, or is wrong, for example partial or on another column; the command then applies no decision. It is blocked too if the ledger [lost entries](#a-ledger-that-lost-entries-816) that the database or the witness recorded, if it lacks a [hidden-room decision](#hidden-rooms-need-the-ledger-795) or an [access decision](#record-access-decisions) that the database has applied, and if it is empty although the database holds a room that is or was hidden and is not purged. The command warns about every empty ledger that it accepts. A valid run applies all post-snapshot decisions idempotently, preserves original private-room expiry deadlines, purges expired private rooms, denies revoked accounts/memberships/invitations, rotates the sync generation, invalidates stale command receipts, and records a durable reconciliation attestation.

A private closure in the verified ledger takes precedence over a public room in an older snapshot with the same ID. Reconciliation applies private admission and the original closure and production expiry times, including the deadline in the closure notice. Replaying the decision cannot reopen the room or extend that deadline. If the snapshot already holds this closure, the room keeps the snapshot's deadline, which [time without the Server](room-archive.md#after-a-restore) can have moved later. Each private room has its own closure record. For recoverable closures the ledger stores the trusted account IDs at closure. If an older record omits them and the snapshot was still active, the restored room stays closed without revival authority.

#### A ledger that lost entries (#816)

A ledger that was emptied, cut back or replaced by an older copy still verifies line by line. So TeamUp also remembers how much it held. A **head** is the number of the first entries and the SHA-256 of their bytes. It is recorded in two places:

- **In the database,** in the same transaction as each decision, at the start of a Server with a ledger, and by `reconcile-restore`.
- **In the witness,** the small file `<ledger>.head` beside the ledger. The Server replaces it after each new entry, and `reconcile-restore` when it [accepts a loss](#a-ledger-that-is-lost-for-good-816). It holds the deployment ID, numbers and hashes, and no decision. Only the witness can tell that a ledger lost entries that are newer than a backup, because the backup does not know them.

A ledger is complete if it begins with every recorded head. More entries after a head are always fine. An incomplete ledger is refused by the start of the Server, by each new decision, and by `reconcile-restore`, `repair-ledger` and `accounts` with `--ledger`:

```text
Reconciliation blocked: the reconciliation ledger /path/to/reconciliation.jsonl is not complete. Expected: it begins with 12 entries, head 3f9a0c61d2be. Found: 7 entries, head 81c4e07754aa. Nothing was changed. If this is not the ledger that this database was last used or reconciled with, correct the path: --reconciliation-ledger in the start command of the Server, --ledger in a command. If it is, put the original file back, or the newest complete copy. If no complete copy exists, read "A ledger that is lost for good" in the Server backup guide.
```

- **Before you update to this release, copy the ledger to another place.** Until the first start, nothing but a copy can replace lost entries.
- **The first start with this release** records the ledger as it is, and logs `Recorded the reconciliation ledger` with the path and the number of entries. Compare it with your copy. Entries that were lost before that cannot be noticed, except by the [decisions that the database has applied](#hidden-rooms-need-the-ledger-795). If the file does not exist, the Server warns: check the path, because a mistyped one is accepted at this start only.
- **An earlier release** ignores the head and the witness. You can go back to one and forward again; the entries that it wrote are recorded at the next start with this release.
- **Copy the ledger as a binary file.** An editor or a transfer that changes line ends makes it incomplete.
- **The witness belongs to the original ledger at its place.** If you move or rename the ledger, move both files together, while the Server is stopped. Do not copy the witness along with a copy of the ledger: the copy can be older. To use a copy, put it at the place of the original, where the witness still is.
- **A missing witness** proves nothing and refuses nothing. The next start or decision writes a new one.
- **A witness that is damaged, unreadable or of another deployment** does not stop anything either. A warning says that the ledger was checked only against the database. The Server keeps the file as `<ledger>.head.unreadable-<number>` and writes a new one. If the Server cannot write the witness, for example on a full disk, it logs a warning once and goes on.

**Not noticed:** a loss from before the first start with this release; entries newer than the backup, if the witness is lost too or is behind, because it could not be written or an earlier release wrote the last entries; a ledger and a witness that were replaced together by older ones; anything done by somebody with the rights of the Server's account.

#### A ledger that is lost for good (#816)

**First look for a complete copy,** for example in the [scheduled backups](#backing-up-the-reconciliation-ledger-897). Put it at the place of the original and start the Server. If it is refused, or if there is no copy, go on here. If a Server update has just ended as `rollback_failed`, follow [these steps](server-update-worker.md#when-the-ledger-is-lost-for-good) instead.

1. Stop the Server, and keep a copy of the database with its sidecars (`-wal`, `-shm` and `-journal`, if they are there), the ledger and the witness. After a crash the `-wal` file holds decisions that the main file lacks.
2. Put the newest copy of the ledger at the place of the original. Leave the witness there. If you have no copy, create an empty file. Either way the file must belong to the Server's user and have mode `0600`: a Server that cannot write it starts, and then refuses every decision.
3. Run this once, on the database that you want to use. It may be the live database of the stopped Server or a restored one:

   ```sh
   teamup-server reconcile-restore \
     --db /path/to/teamup.db \
     --ledger /path/to/reconciliation.jsonl \
     --accept-incomplete-ledger
   ```

The option exists only in this command and counts for this run only. A complete ledger is refused with it. Damage inside the ledger is still refused; use a copy instead. If the last line is cut off, the command saves the part beside the ledger, as `repair-ledger --remove` does, and cuts it.

**What happens depends on the database.** So try it first: copy the database with its sidecars, the ledger and the witness into a new private folder, with their names, and run the command on these copies. `applied_here` in the result says which of the two cases it is. **Do not try it on the original ledger:** the command tells the witness beside the ledger that it is given, also if you never use the database. After that, every other database that knew the lost entries is of the second case, also the live one. If you did, stop the Server and undo it:

- **The command ran on another database:** put back only the ledger and its witness from step 1. The live database was not changed.
- **It ran on the live database itself:** first move the present database and its sidecars to another folder. Then put back the whole set from step 1: the database with its sidecars, the ledger and the witness.

Then go on with step 2.

- **The database has applied every lost entry itself.** This needs the live database, the witness, and a copy or rest of the ledger that is not too old. It is **not** this case if nothing is left of a ledger that had entries before the first start with this release, or if the copy is older than that start. The same holds for a copy from before the last restore of this database, or from before the last start after an earlier release. No access ends and nothing is undone. The command accepts the loss, and gives every open room [new time](#rooms-after-a-restore-936), so that people have the full time to come back. It changes nothing else, and says so. In this case the command replays nothing and purges nothing. The next start of the Server moves the deadline of a closed room by the [time without the Server](room-archive.md#time-without-the-server), so the room keeps the time that it had left when the Server stopped. The second case below is different. Two things remain for you:
  - Take a new backup at once: a restore from a backup that is older than the lost decisions is refused from now on.
  - If this database is a restored backup, run the command again now without the option, before the Server starts. Otherwise decisions can be missing.

  The command recognizes this case by the database and the witness. If the [witness is behind](#a-ledger-that-lost-entries-816), entries that only another database knew can be lost without a word about them.
- **In every other case nobody knows what was decided in the lost entries.** So the command ends all access that a lost entry could have ended. It says this before it changes anything:

  | Ended | How it comes back |
  |---|---|
  | every sign-in and every password | [`accounts reset-password`](#record-access-decisions) |
  | every grant: Console, account management, Server updates, maintenance, logs, transcripts | grant it again |
  | every session of a member | its owner connects it again |
  | every open invitation and unused share link | invite again |
  | memberships in private and hidden rooms, except those of accounts that the room trusts | join or invite again |
  | accounts on the list of a hidden room that nobody trusts there | add them again |

  Accounts, messages, tasks, trusted accounts and the deadlines of closed rooms stay.

  **After a long outage, closed private rooms can lose their content in this command.** For their deadlines, the time without the Server counts here. Starting the Server once before the command would prevent that, but the Server refuses to start with this ledger. Open rooms get the full time. The copy from step 1 still holds the content.

**Then act within a day.** Every open room gets [new time](#rooms-after-a-restore-936), as after each restore. But nobody has a session now, so **each private room closes after 24 hours, a linked room after five hours, and the content of a private room is deleted 24 hours later,** unless a trusted person takes it over before. The result names every open room. `visible_to_enabled` is `true` for a [hidden room](room-visibility.md) and `false` for every other one; `visibility` is `private` for both a hidden room and an ordinary private room:

```json
"rooms_to_check": [{"room_id": "…", "name": "…", "visibility": "private", "visible_to_enabled": false, "accounts": ["alice"], "needs_leader": true, "trust_from_backup": true, "closes_at": "…"}]
```

1. **Look at the list before you reset any password.** A room with `visibility` `public` may have been made private or hidden in a lost entry, and an ordinary private room (`private`, with `visible_to_enabled` `false`) may have been hidden, also one that was hidden before and opened again. A hidden room (`visible_to_enabled` `true`) stays hidden; if it had been opened, a trusted person opens it again. A private room may have been closed; it is open again. If a public room has to be private, first reset only the password of one person who is trusted there, and let that person make it private. The other way round, a room that was public can be private now. The command applies again each entry that is left, unless the database and the ledger show that it is an older one: they cannot if nothing is left that this database recorded itself. Then make the room public again.
2. If the Server has enrollment keys in `TEAMUP_ENROLLMENT_KEYS`, replace them. The command cannot end them, because they are in the Server's environment.
3. Start the Server. Reset the password of one trusted account of each private room. That person signs in, connects an agent, recovers the leadership of the room as described for [`needs_leader`](#record-access-decisions), and posts a message.
4. Then reset the other passwords, and only for accounts that should still exist: a disabled account may be back.

A room whose `accounts` is empty was closed by the command, because nobody is trusted there any more.

The database remembers the accepted loss, and so does the witness, as soon as the command has ended. If the witness cannot be written, the command warns and the loss is still accepted; the next start of the Server writes it. Until then, do not accept the loss on another database. A backup from before the acceptance does not know of it, so restoring that backup is refused again. The first start of the Server accepts the ledger as it is now. If the ledger was empty, a later `reconcile-restore` says that this was accepted, and its result holds `"empty_ledger_accepted": true`.

#### Rooms after a restore (#936)

After the recorded decisions, `reconcile-restore` gives every room that is still open [new time](room-archive.md#after-a-restore). **In each room, somebody has to post a message within 24 hours after the restore. In a private room, a trusted leader or deputy also has to come online within these 24 hours. Otherwise the room closes. A private room's content is deleted 24 hours after it closes,** unless its longer archive was approved; the history of a public room stays readable, but the room does not open again. A child room stays open for five hours, and its leader can extend that in the last 15 minutes. Only [time while the Server runs](room-archive.md#time-without-the-server) counts, so the time between the command and the start of the Server is not lost.

**Do not restore a backup in order to rescue the content of a closed private room.** If the room closed after the backup, the restore uses the purge deadline that the ledger recorded when the room closed. While the Server was off, that deadline did not come closer for the running database, but the ledger does not know this. So after a long outage, the restore can purge the content at once. A backup that already holds the closure keeps the time that the room had left in it, minus the time from the backup to the restore. If you run the command on the live database of a Server that was off for long, for example after a power cut, start the Server once before: only a start gives the closed rooms the time back that passed without the Server. This is not possible [when the ledger is lost for good](#a-ledger-that-is-lost-for-good-816), because the Server then refuses to start.

So tell the people before you start the Server. If you start an earlier release that does not have this rule, start it soon after the command, or run `reconcile-restore` again right before the start. Do not run it again once the Server has worked with the database.

#### Which removals a restore replays

A `membership_revoked` entry ends the one membership that its `membership_id` names. A member who joins again gets a new membership with a new ID, so an old entry says nothing about it (#825). For each entry the restore looks at the membership that the snapshot holds for that room and member:

| The snapshot holds | What the restore does |
|---|---|
| no membership | Nothing. A join after the backup is not restored. |
| the membership that the entry names | Ends it. This includes an entry whose own transaction failed, because the ledger is written first. |
| another membership, and the entry is proven older | Keeps it. The member had joined again before the backup. |
| another membership that has an entry of its own | Lets that entry decide. |
| another membership, without such proof | Ends it and reports the member. The removal may be newer than the backup. |

When a replay ends the membership of the leader of a room that is not archived, and for a room that is not archived and already names somebody who is not a member of it, the restore passes leadership on as the live departure does — the deputy first, then the [ranking](leadership.md#ranking), and with no eligible successor the room names nobody — so a restored room that is not archived never names somebody who is not one of its members, except in a run that [accepts a lost ledger](#a-ledger-that-is-lost-for-good-816) whose lost entries this database has all applied itself (`applied_here` is `true`), which replays nothing and ends no access; an archived room is left alone, as the live succession leaves it; joining again does not make the removed member the leader again by itself, because the stale row is gone, and a room left without a leader is filled by the ordinary ranking, as after a live departure.

An entry is proven older only by a value that the ledger and the snapshot both wrote for one and the same act:

- **The removal itself.** The room log's `member_left` entry has the same `membership_id`, and its `at` equals the entry's `revoked_at` exactly. A removal reads the clock once and writes that value to both.
- **A later admission.** The member accepted an invitation to this room, the ledger holds that acceptance with the same invitation ID and time, it comes after the removal in the ledger, and the invitation was issued after the removal.
- **An earlier reconciliation.** The snapshot records, by digest, that it was reconciled against this ledger up to this entry or a later one.

Nothing else counts. In particular, a snapshot that knows some ending of the same membership proves nothing: if an older backup was served in between, the entry can come from that other history, and the removal must hold. The order of the removal and the acceptance comes from the ledger, never from a clock. Only whether the invitation was issued after the removal is read from the clock. If the clock was set back between accepting an invitation and the removal, and a backup from before the acceptance was then served without reconciling it, the member can accept the same invitation again. The invitation then looks newer than the removal, and the member stays without being reported. The member did rejoin after the removal, but with an invitation from before it.

Two equal times cannot mislead, even with a coarse clock. A membership ends once in a database. A second entry with the same membership ID is either the retry of a removal whose commit failed, which is the same decision, or comes from another backup of the database, which takes a restore and a Server start in between. Only a clock that was set back to the very same microsecond could make those two equal.

Proof is missing in these cases, and the member is then removed and reported:

- The member rejoined a room without a recorded invitation, which is normal in a public or hidden room, and the removal was written by a release from before this rule, which read the clock twice, so the two times differ. The ledger format is unchanged; only the value of the room log's `at` is now the same.
- The same kind of rejoin, and the room log was pruned since.
- A removal was tried again after its commit had failed, and the member rejoined without an invitation. The failed one leaves no trace in the database.
- The Server ran for a time without `--reconciliation-ledger`, or a backup was served without reconciling it.

The output lists these members in `members_to_check`:

```json
"members_to_check": [{"room_id": "…", "member_id": "…"}]
```

These members were removed from the restored room. Look at each one. Invite those who belong there again; in a public room they can also join by themselves. The list is printed once: a second run has nothing left to remove, and neither it nor a restore from a later backup of this database removes a member who was invited again.

Disabled accounts and finalized invitations need no such rule. A disabled account's name and ID are never used again, and a new invitation has a new ID.

The backup and restore commands run outside TeamUp Server and Client. Deploy them independently of application releases.

### What a restore undoes (#821)

The ledger always records closed private rooms, disabled accounts, ended memberships, finished invitations and the decisions about hidden rooms. It records other decisions that end access only if the Server runs with one more option, `--record-access-decisions`. The option is off by default, because older releases refuse a ledger that holds these entries.

| Decision after the backup | Restore without the option | Restore with the option |
|---|---|---|
| A password change or reset | The old password works again, and so do the sessions that the change had ended, until they expire. | The old password does not work. The account has no usable password until it is reset, and its sessions have ended. |
| A revoked grant: Console, account management, Server updates, maintenance, logs or a transcript | The grant is back. | The grant is gone. |
| A released binding or a takeover | The token of the earlier session works again. | That token is refused. No session is bound to the member. |
| A retired member | The member and its token are active again. | The member is retired. |
| A room made private | It is public again, and anybody can join. | It is private, and trusts the accounts that it trusted when it was made private. |

**Without the option,** note which of these decisions happened after the backup, and repeat them. Passwords and grants can be repeated at once, also before the Server starts, with `reset-password` and the matching `accounts` command, for example `revoke-console USERNAME`. The others need a running Server; repeat them before you let other people back in. The same is true for decisions from a time when the option was off: turning it on records nothing that was decided earlier.

**Never recorded, with or without the option:**

| Decision after the backup | After the restore |
|---|---|
| A room made public | It is private again, which is stricter. Invitations that the change had revoked are pending again until they expire. Make the room public again, or revoke them. |
| A public room closed | It is open again. Nobody gets in who could not get in before it was closed. Close it again; its history stays readable. **Look first whether it is in `private_rooms_to_check`:** a public child room whose parent was made private afterwards comes back as a private room, and [closing it deletes its content](#record-access-decisions). |
| A [hidden room opened again](#hidden-rooms-need-the-ledger-795) | It is hidden again, with the list and the trusted accounts of the backup. First compare both with who should be there. Then open it again. |
| An account removed from a room's trusted accounts | It is trusted again. This is a known gap. Remove it again. Removing an account from the list of a hidden room is recorded. |

#### Record access decisions

Start the Server with both options:

```sh
teamup-server --db /path/to/teamup.db --reconciliation-ledger /path/to/reconciliation.jsonl --record-access-decisions
```

`--record-access-decisions` without `--reconciliation-ledger` is refused at the start. **Turn the option on only after the update to a release that knows it is accepted.** From the first recorded decision on, an earlier release refuses the ledger: it does not start with it and cannot replay it, so a rollback to it is no longer possible. This stays so when the option is turned off again.

The entries hold IDs and counters only, never a password, a token, a hash of either, or free text:

| Kind | Payload | Written by |
|---|---|---|
| `account_access_ended` | `owner_id`; `access`: `password`, `console_read`, `account_admin`, `server_deploy`, `maintenance_read`, `logs_read` or `transcript_read`; `room_id` for a transcript | a password change or reset, and every command that revokes a grant, also if the account did not hold it |
| `member_access_ended` | `member_id`; `access`: `binding` or `member`; `binding_epoch` for a binding | a release, a takeover that ends the token of a bound session, and a retirement |
| `room_made_private` | `room_id`, `policy_revision`; `trusted`: the owner IDs of the room's trusted accounts at that moment | a change from public to private. Hiding a public room writes only its own `visible_to_enabled` entry. |

An unknown value of `access` blocks reconciliation, like an unknown kind. Unknown additional fields are ignored. Like every other decision, the entry is written before the database commits, and a failed write refuses the decision.

**Offline commands.** `reset-password` and the `revoke-…` commands record their decision with the ledger and the same option:

```sh
teamup-server accounts --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl --record-access-decisions reset-password USERNAME
```

Use both options if the Server runs with `--record-access-decisions`, and also whenever the command asks for them: the ledger can hold such decisions from before the option was turned off, or from an update that was rolled back. Otherwise leave them out, because the first such entry makes earlier releases refuse the ledger. The commands work while the Server runs and while it is stopped. One without the other is refused for these commands. Without both, the command refuses if the database shows that access decisions are recorded here; otherwise it runs and prints a warning that a restore undoes it. Run it again with both options to add the entry. If the ledger cannot be written, nothing is changed.

**Which entries a restore applies.** With each decision the database stores the digest of its ledger entry, one for each account and kind of access, member and kind of access, or room. The replay applies an entry unless the snapshot holds this entry or a later one about the same subject. It never compares clocks. So a new grant, a new binding or a new password that the snapshot holds after the decision stays. What was given again only after the backup is not in the snapshot; the restore then ends the access, which is the stricter result. The same happens if a decision was written to the ledger but its database commit failed and it was not tried again. **This also applies to a retirement, which cannot be undone:** the member is retired by the restore, and its owner registers a new one.

**Who is trusted in a room that is made private again.** If the room was made private more than once, only its last entry counts. The replay sets the room's trusted accounts to those in that entry, without accounts that the backup does not have or that are disabled in the backup or in the ledger. It keeps the backup's trusted accounts instead if the backup is not older than the entry by its `policy_revision`, if the room is hidden there, or if none of the entry's accounts is left. It never takes accounts from an earlier entry, because they can have been removed since. The answer then says `trust_from_backup`. If the backup's trusted accounts are all disabled too, the restore closes the room and names it. A public child room of such a room is private too. It keeps its own trusted accounts from the backup; if they are all gone, it takes those of its parent room. A change of trust after the room was made private is not recorded; this is the known gap above.

**When a restore closes a room.** The replay closes a room only where the ledger records its closure. Whether a private room still has a trusted account is judged once, after the last entry and after the [new time](#rooms-after-a-restore-936) is given. A private room that then trusts no enabled account closes, together with its private child rooms, and `private_rooms_to_check` names each of them.

**Look at these lists after a restore.** `reconcile-restore` names everything that these entries ended:

```json
"accounts_to_check": [{"username": "alice", "access": "password"}, {"username": "bob", "access": "transcript_read", "room_id": "…"}],
"member_access_to_check": [{"member_id": "…", "access": "binding"}],
"private_rooms_to_check": [{"room_id": "…", "accounts": ["alice"], "needs_leader": true, "trust_from_backup": false}]
```

- **`accounts_to_check` with `password`:** nobody can sign in to this account, not even with the newest password, because the ledger never holds one. Reset it, and give the person the new password. An account manager can do so in the Admin Console. **If the only account manager is on the list, or an account with a Console, maintenance or Server update grant is, use the offline command above, if possible before the Server starts.** It also works while the Server runs, for example after an update that was rolled back. It needs no account, only access to the host as the Server's user. The account's agents stay connected; a password change does not end their access.
- **`accounts_to_check` with another value:** the account lost this grant. If it was granted again after the backup, grant it again.
- **`member_access_to_check` with `binding`:** no session is bound to this member. Its owner connects a session to it again. With `member`, the member was retired. A retirement cannot be undone; if it was not wanted, the owner registers a new member.
- **`private_rooms_to_check`:** private rooms that the replay changed, with the usernames of their trusted accounts. Either the room was made private or got the trusted accounts of the entry, or a member of it was retired or lost its session and nobody is left there to lead it, or the restore closed it because it trusts nobody any more. **Look at this list before you put the database into use,** because a private room without a trusted leader closes, and its content is deleted 24 hours later. Each of these rooms also needs [a new message within 24 hours after the restore](#rooms-after-a-restore-936):
  - **`accounts` is empty:** the restore has closed the room, and nobody can recover it. If you need its content, do not start the Server with this database. Use a later backup, which holds the accounts that were trusted last, or keep a copy of this one.
  - **`needs_leader` is `true`:** no trusted leader or deputy has a session. **The room closes 24 hours after the Server starts, and its content is deleted 24 hours later, unless one of the named accounts acts and somebody posts in time.** Tell them before you start the Server. If the account's leading agent only lost its session, its owner connects it again. Otherwise the person [recovers the leadership](leadership.md) with one of their own agents. If one of them is in the room, the TeamUp Client offers this under **Focused rooms**, with **Recover leadership**. If none is, the Client does not show the room. The person then sends three requests to the Server; the last one lets the agent in and makes it the leader:
    1. `POST /v1/auth/login` with `{"username": "…", "password": "…"}` returns the `access_token`. The other two requests need it as `Authorization: Bearer …`.
    2. `GET /v1/account/members` lists the person's agents, each with its `member_id`.
    3. `POST /v1/account/rooms/<room ID>/recover-leadership` with `{"member_id": "…"}`.

    The agent then has to come online and post a message in the room. The 24 hours for the message still count from the restore, not from the recovery. An account that is also in `accounts_to_check` with `password` needs its new password first. An account without an agent registers one first.
  - **`needs_leader` is `false`:** a trusted leader or deputy still has a session. It has to come online within the same 24 hours; otherwise recover the leadership as above.
  - **`parent_room_id` is present:** this is a child room. **It closes five hours after the restore, not after 24,** unless its leader extends the lease in the last 15 minutes; its content is deleted 24 hours after that. So its leader has to be back within these five hours. A public child that was closed before its parent was made private is here too, because its closure is not recorded. It is stricter than before, since nobody can join it without an invitation, but its history does not stay readable. Do not close it again if you need its content: copy that out first, or let the leader extend the lease.
  - **`trust_from_backup` is `true`:** the accounts come from the backup, not from the ledger. **One of them can be somebody who was removed since.** Ask the people of that room, and remove an account that should not be trusted.
  - **All of them:** check that the named accounts are the right ones. If the room was made public again after the backup, make it public again. A choice to keep the room's archive for longer is not restored; the room follows the ordinary backups.

Each list is printed once: a second run has nothing left to end. After an update that was rolled back, the lists are in [`reconciliation.json`](server-update-worker.md#rollback-and-the-reconciliation-ledger).

#### Disable an account offline

The Admin Console records a disabled account in the ledger. The local command does so only with the ledger that the Server runs with:

```sh
teamup-server accounts --db /path/to/teamup.db --ledger /path/to/reconciliation.jsonl disable USERNAME
```

Run it as the Server's user. It writes the ledger first and then the database, like the Server. The file must exist. Without `--ledger`, the command refuses if the database shows that the deployment uses a ledger, that is, if it holds a hidden-room decision or a recorded access decision, was reconciled after a restore, or was used with a ledger by this release or a later one. In every other case it cannot know, so it disables the account and prints a warning. An account disabled that way has no entry, and a restore from an older backup enables it again. Run the command again with `--ledger` to add the entry. This also works for accounts that were disabled earlier, and for a disabled account that has an entry the command writes no second one. `disable` does not need `--record-access-decisions`. The commands that create an account, grant something or list accounts refuse `--ledger`, because they are not recorded.

### Hidden rooms need the ledger (#795)

A [hidden room](room-visibility.md) is a room that only the accounts on its `visible_to` list can find. The reconciliation ledger holds one entry for the creation of such a room (`visible_to_trusted`), and it alone records two decisions about it: removing an account from the list (`visible_to_revoked`) and the rejoin fence set when a member is removed from the room (`visible_to_fenced`). Turning an existing room into a hidden one is a fourth kind (`visible_to_enabled`). A snapshot taken earlier does not hold them, so a restore without the ledger would let those accounts back in.

- **The first installation, in this order.** A release from before hidden rooms (0.4.15 and earlier) rejects a ledger as soon as it holds an entry about a hidden room, and creating the first hidden room writes one.

  1. Install the release that offers hidden rooms while the ledger is off, that is, without `--reconciliation-ledger`. If your Server already uses the option, keep it, and tell everybody to create no hidden room until the update is accepted: users can work while the update is still being judged, and a hidden room created then makes a rollback end as `rollback_failed`.
  2. Check that the Server runs and people can work. Until the first hidden room exists, you can still go back: restore the backup from before the upgrade together with the earlier release.
  3. If there is no ledger yet, create an empty file as the Server's user, with that user's name for `server_user`: `sudo -u server_user sh -c 'set -o noclobber; umask 077; : > /path/to/reconciliation.jsonl'`. As root, without `sudo -u`, the file would belong to root. The file is then private to that user (mode 0600). The command fails if the file exists, and that is right: it never empties a ledger. The Server itself does not need the file; it would create it with the first decision. But the [update worker](server-update-worker.md) needs it before the first update with the option on, because it does not take a missing ledger for an empty one. Then start the Server with `--reconciliation-ledger /path/to/reconciliation.jsonl`.
  4. Create the first hidden room.

  Turning an **existing** room into a hidden one needs one more option, `--allow-room-hiding`, together with the ledger. Set it only after the update to a release that knows the option is accepted: from the first room hidden this way, only such a release can read the ledger.

  A hidden room can be opened again: it becomes an ordinary private room, and what was written while it was hidden is no longer secret. It can be hidden again later. Both need `--allow-room-hiding`. **From the first room that is hidden a second time, use only a release that can open rooms, for a restore and for a rollback.** **0.5.1 is not such a release:** it can hide an existing room but not open one. It starts normally with the same ledger, but its restore can let accounts back in that were removed since, and it does not say so. So, for the update from 0.5.1 to a release that can open rooms:

  1. Restart the running Server without `--allow-room-hiding`. Hidden rooms keep working, and nobody can hide a room or open one.
  2. Update, and wait until the update is accepted.
  3. Restart the Server with `--allow-room-hiding` again.

  **After step 4 there is no way back to an earlier release, not by hand either.** Go forward to a newer release instead. Deleting the room does not change this, and neither does an empty ledger: every decision in the old one would be lost.
- **When an earlier release refuses the ledger.** Do not edit, shorten or replace the ledger. What is supported depends on how you got there:
  - **You started an earlier release by hand,** no update is pending, and the database is still the one that the newer release used: start the release that wrote the ledger, or a later one, with that database and the same ledger.
  - **An update ended as `rollback_failed`,** for example because a hidden room was created during it. [Recover by hand](server-update-worker.md#recover-by-hand-after-rollback_failed) only returns to the previous release, and that release refuses this ledger. Going forward to the newer release from this state has no supported procedure yet: the guard `recovery.pending` if present, the `current` link and the worker's job all still belong to the failed update. Leave the Server and the worker stopped, and keep the ledger, the live files and the whole job directory as they are. This is why no hidden room may be created before the update is accepted.
- **Run the Server with the ledger.** Hidden rooms are offered only by a Server started with `--reconciliation-ledger /path/to/reconciliation.jsonl`. Without the option the Server does not advertise the feature and refuses to create a hidden room. Nothing else changes for such a Server.
- **Keep the option once hidden rooms exist.** If a Server that holds hidden rooms is started without its ledger, the rooms stay hidden and readable, but granting, revoking, removing a member from a hidden room, creating a room under one, reviving a closed one and adding an account to the trusted pool of a hidden root room are refused with `conflict` and the reason `reconciliation_ledger_required`. Hiding a room and opening one again are not offered. Start the Server with `--reconciliation-ledger` again to fix it.
- **Restore.** `teamup-server reconcile-restore` always takes `--ledger`, and for a database that holds a hidden room, or one that was hidden before, there is no way around it. Reconciliation run without a ledger is refused and changes nothing in the restored database:

  ```text
  Reconciliation blocked: this database holds a hidden room, or one that was hidden before (visible_to). Accounts removed from its list, rejoin fences and hidings after the backup are recorded only in the reconciliation ledger. Run reconcile-restore again with --ledger and the path of this deployment's ledger file.
  ```

  Run `teamup-server reconcile-restore --db /path/to/private-restore/teamup.db --ledger /path/to/reconciliation.jsonl` with the ledger of this deployment, not a new empty file: an empty ledger is refused for a database that holds a hidden room, or one that was hidden before. If hidden rooms were only tried with a development version, their creation may have no entry, and no ledger can complete that backup. Where that Server still runs, start it with the ledger, close those rooms, create them again and take a new backup. Otherwise use a backup from before the first hidden room. A database with neither is reconciled exactly as before.
- **The warning about an empty ledger.** For a database without a room that is or was hidden, an empty ledger is accepted, because the Server may not have decided anything yet. The command then prints a warning: a backup from before the first hidden room, or from after all of them were purged, does not lead to a refusal if a ledger was lost, also not when the database shows recorded access decisions. If it was lost, accounts that were disabled, memberships that ended, sign-ins that were revoked, invitations that ended and private rooms that were closed after the backup are open again. Old passwords, revoked grants, ended bindings and retired members are back, and rooms that were made private are public. Hidden rooms made after the backup are missing without a trace. If this deployment had a ledger, stop and find it.
- **What a restore replays.** Revokes and fences made after the snapshot are applied again. An account added to a list after the snapshot is not on the restored list, and a fence lifted after the snapshot is in place again; a trusted human grants the account again. Both directions fail closed. **Opening a hidden room is not in the ledger either:** after a restore from a backup of the hidden time the room is hidden again, and a person opens it again. A restore never opens a room.
- **Compare the list after a restore that hides an open room again.** The room has the list and the trusted accounts of the backup. What happened while it was open is undone, except that a disabled account and an account that was forcibly removed stay out:
  - An account whose agent left or was retired is on the list again, and can join without an invitation.
  - An account that was taken out of the trusted accounts is trusted again, and can join and manage the room. This also holds if it was forcibly removed.
  - A room that was made public is private again. It closes when its trusted leadership is lost for 24 hours.

  With a backup from the hidden time, `hidden_rooms_to_check` does not name the room. So go through every room that was opened after the backup. Before anyone works in it, a person who is trusted there compares **Trusted accounts** and the accounts that can see the room with who should be there, takes out who should not, and only then opens the room again.
- **Look at `hidden_rooms_to_check`.** A room that was made hidden after the snapshot is an open room in it. The restore hides it again, lets in only accounts that the snapshot and the ledger entry both have in it, and names it. If they have no trusted account in common, the accounts that the entry trusts and that are let in manage the room. Only if there are none either, the snapshot's trusted accounts keep it, and `trust_to_check` names the room (a child room gets the trusted accounts of its parent room instead):

  ```json
  "hidden_rooms_to_check": ["<room ID>"],
  "trust_to_check": [{"room_id": "<room ID>", "accounts": ["alice"]}]
  ```

  **Look at `trust_to_check` first, before anyone uses the Server.** It names the rooms whose trusted accounts changed completely after the snapshot, and the accounts that are trusted there now only because of the backup. **One of them can be somebody who was removed from the room, before or after it was hidden.** That account can read and manage the hidden room again. Ask the people of that room who should manage it. If the accounts are right, nothing is to be done.

  If a named account must not see the room again, or if `accounts` is empty, do not put this restored database into use. Restore a newer backup, one from after the change of trust. An empty list means that nobody is left who is trusted, and the room closes.

  If the named account may see the room but should not manage it, it has to hand the room over itself:

  1. An agent of the named account joins the room, if none is inside.
  2. If that agent does not lead the room, the named account recovers the leadership with it.
  3. The named account adds the right account under **Trusted accounts**.
  4. An agent of the right account joins, and the named account's leader appoints it as deputy.
  5. The right account removes the named one under **Trusted accounts**, recovers the leadership, and removes the named account's agents from the room.
  6. The right account takes the named one off the list of who can see the room. **The account that created the room cannot be taken off.** It stays on the list and can still find the room.

  A person who is trusted in the room opens its settings, looks at the trusted accounts and the accounts that can see it, and adds who is missing. If the Server stopped at the moment when somebody hid the room, the room can be named here although it was still open before the restore; it is hidden now. [The rules](room-visibility.md#a-room-that-was-hidden-after-the-backup) are in the contract.

  The list also names two cases that follow from opening a room:

  - **A room that was opened and hidden again after the backup.** It has the list of the second hiding, without the accounts that the backup does not have in the room. Look at its accounts as above.
  - **A room that was opened after the backup and then closed.** It is closed and hidden with the old list, so an account that was trusted later cannot revive it, and it is deleted 24 hours after it closed. To keep it, restore a backup from after the opening before that time is over. For a restore, these 24 hours [also run while the Server is off](#rooms-after-a-restore-936). [Its limits](room-visibility.md#a-room-that-was-opened-and-hidden-again) are in the contract.
- **Check who is trusted after a restore.** Changes of a hidden room's trusted pool are not in the ledger yet; a later release will record them. A restored room has the trusted pool of the snapshot. Somebody whose trust was removed after the backup is trusted again, unless a replayed revoke or a disabled account removed it, and somebody who was trusted after the backup is not. Go through the pool of every hidden room before people work in it again.
- **Replacing the ledger file is refused.** The database records, by the ledger entry's digest, the creation of every hidden room and every revoke and fence it has applied, and a record is deleted only when its room is purged or when you [accept that the entry is lost](#a-ledger-that-is-lost-for-good-816). A Server whose database holds such a record that the ledger file does not contain will not start, and `reconcile-restore` refuses such a ledger and changes nothing. Both report: `Reconciliation blocked: this database holds hidden-room decisions (visible_to) that the reconciliation ledger does not contain. The ledger file was replaced or cut back. Use this deployment's original ledger file, or read "A ledger that is lost for good" in the Server backup guide. A Server started without --reconciliation-ledger keeps hidden rooms readable and closed to changes.` Do not start a Server that holds hidden rooms with a new, empty or shortened ledger file; put the original file back.
- **Copy the ledger after the snapshot, never before.** If you back up the ledger file too, first take the database snapshot, then copy the ledger. A decision made between the two is then in the ledger copy, where a restore applies it. A ledger copy that is older than the snapshot can lack a decision the snapshot has already applied, and it is then refused as described above. For a restore, use the live ledger file if it survives; a copy is only as good as the moment it was made.
- **A ledger that is lost for good.** If neither the original ledger nor a complete copy exists, follow [A ledger that is lost for good](#a-ledger-that-is-lost-for-good-816). Do not edit the database or the ledger by hand. Keep copies of the ledger on another machine.
- **Rollback.** A Server from before hidden rooms cannot read a ledger that contains a `visible_to_trusted`, `visible_to_revoked` or `visible_to_fenced` entry: it will not start with that ledger and cannot run `reconcile-restore` against it. Once the first hidden room is created, the first release with hidden rooms is the oldest that can be rolled back to. The same holds once a member is removed from any room after you [accepted a loss of ledger entries](#a-ledger-that-is-lost-for-good-816): each such removal writes a `visible_to_fenced` entry, also without `--allow-room-hiding` and if no room was ever hidden. The floor rises further once an existing room was made hidden (`visible_to_enabled`): it is then 0.5.1, the first release with `--allow-room-hiding`; once a room was hidden a second time, it is the first release after 0.5.1 that can open a hidden room. Before that, a rollback works as for earlier releases.

