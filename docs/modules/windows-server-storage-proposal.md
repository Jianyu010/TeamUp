# Windows Server storage privacy

**Draft for [#492](https://github.com/Jianyu010/TeamUp/issues/492).** Source inventory at [6337dfb383306fe1543505d91c5236568b5f59fa](https://github.com/Jianyu010/TeamUp/tree/6337dfb383306fe1543505d91c5236568b5f59fa). Paths and lines refer to that revision. The [backup](server-backup.md), [update worker](server-update-worker.md) and [designated Client](designated-client.md) contracts remain in force. The Windows policy below awaits review.

## Evidence and limits

Junfei reported two isolated starts in TeamUp Backend Design msg-64145. Windows 10.0.26300 x64, CPython 3.12.10, local wheel installation, Server and Core 0.4.12.dev36, loopback and an ephemeral port. Initial startup and restart on the same synthetic database each returned 200 for /v1/version and 401 for anonymous /v1/members/me. This covers local wheel startup only. Installer, service identity, ACL enforcement, backup, restore and updates remain unverified.

The earlier Windows release trace at f6fd6396 reached scripts/ops/snapshot_sqlite.py:62 in both Native migration nodes. Missing os.geteuid stopped the parent ownership check before publication. Native migration remains Invalid. The following inventory is a source review. No repeat startup or real data access was performed.

## Current checks and write order

### Server and adjacent data

- server/src/teamup_server/main.py:65–111 passes the database path to Collaboration. client/shared/core/src/teamup_core/collaboration.py:3176 opens SQLite and :9414 creates the private archive directory when needed. SQLite may create files at open or write time. These sites do not establish a Windows owner or DACL for the directory, database or sidecars.
- server/src/teamup_server/maintenance_notices/__init__.py:60–108,121–138 requires an effective UID, checks ancestry and parent ownership and write permissions, and inspects sidecars and the regular owner-only file. It creates a missing file exclusively with mode 0600 and checks again. Without geteuid this path raises MaintenanceNoticesUnavailable before creation.
- agent.json belongs to the Client. Under client/shared/src/teamup_client/, _designated.py:21–38,65–116 creates the authority directory and database before writing grants. Lines 147–160 check the directory, profile, pin and database on reopen. _room_runtime.py:20–35,45–51 creates and checks the room directory, locks the endpoint and, if needed, writes a temporary grant, links it into place and removes the temporary name. ipc.py:161–181 reads via private_file and validates grant shape and socket location. _local.py:26–91 checks type and symlinks on Windows without checking owner SID or DACL there. Type failure can follow creation. The designated Client separately requires owner-only provisioning.

### Backup and restore

Paths below are relative to scripts/ops/.

| Source | Order and failure impact |
| --- | --- |
| dispatch_backup.py:13–41 and capture_backup.py:14–34 | Dispatch reads the configured mapping, restricts request and non-root account syntax and absolute database path, then constructs a sudo command. The mapping selects the run-as identity. Capture creates scratch staging (default /dev/shm) before snapshot_database. Only after success does it hash and stream the snapshot. Unix identities and scratch provisioning are separate prerequisites. |
| snapshot_sqlite.py:17–50,53–97 | Resolve and stat destination parent. Require a directory, effective UID match and no group/other bits. Reject existing destination and SQLite sidecars. Open the directory, stage a fresh 0600 file, back up the read-only source, validate integrity and foreign keys, sync and hard-link without overwrite. Sync the directory. On OSError after publication attempt to remove the new name. Parent validation does not establish source ownership. Directory descriptors and relative linking remain dependencies. |
| pull_backup.py:4,54–92,94–141,264–321 | Unix fcntl is imported before CLI handling. Open the repository without following the final link, require effective UID and exact 0700, then take a nonblocking exclusive lock. Create staging, chmod 0700, receive snapshots and write the manifest with exclusive creation and fchmod 0600. Sync files and validated stage before rename. Root sync error triggers an attempted rename back. Retention failure can leave a published generation. |
| pull_backup.py:144–262,324–349 | Check repository, generation, manifest and expected files. Reads use no-follow opens and require regular files owned by the effective user with exact 0600. Metadata-only checks omit content verification. Cleanup checks abandoned directories before removal. Pruning renames expired generations before deletion. Failure can leave cleanup pending. |
| restore_backup.py:20–61 | Check digest syntax and resolved destination parent (directory, effective owner, no group/other bits) before staging. Open input with O_NONBLOCK, require a regular file, copy to fresh 0600 staging and check its digest. Delegate SQLite validation and publication to snapshot_database. Digest mismatch can follow a temporary write. Input regularity and digest do not establish owner-only access. |

### Update worker

Paths below are relative to scripts/ops/server_update/. The CLI imports worker.py via __main__.py:10–12. Its fcntl import at worker.py:3 prevents stock Windows Python from reaching these checks. Locking, Unix socket IPC, service control, links and durability require separate platform decisions.

| Source | POSIX order and failure impact |
| --- | --- |
| __main__.py:37–80, host.py:41–48,72–116 | Packaging takes a separate branch. Service and acknowledgement set umask 077, read configuration and validate paths, create the state directory with requested 0700, then stat state and socket parent. Require directories owned by the effective UID with no group/other access. Creation may precede refusal. Ordinary stat follows links. Config syntax does not establish config ownership. |
| worker.py:48–84,129–140, host.py:186–203 | Open or create worker.lock before flock. Worker initialization opens jobs.sqlite3 and creates its table before the serve path calls ensure_paths. A database check failure can leave worker files. Recheck private directories, reject a database symlink, normally require a regular file and require a common filesystem with state. Recovery permits a missing database in specific phases. Same device does not prove private ancestry. |
| worker.py:465–489 | Before stale socket removal require a socket owned by the effective UID, then probe it. A live listener or unrelated entry blocks binding. A refused connection permits unlink. Bind precedes chmod 0600. Close removes the address. |
| worker.py:259–339, host.py:257–353,418–451,491–531 | Stage job and release first. Job directories request 0700 with exist_ok. Metadata and aliases may be written before stop. Stop precedes the quiesced snapshot, then switch, start and verify. Snapshot failure can occur with service stopped and staged state present. Metadata and symlink switches use temporary names and replacement. |
| worker.py:347–415, host.py:453–489 | Recovery can arm a guard, stop, restore, switch back, check prepared state, release the guard and restart. Restore uses the saved digest when constructing a missing staged restore, moves sidecars, links the displaced database, syncs and replaces the database. Interrupted recovery can leave displaced files or a staged restore. The resume path depends on existing names. |

Three distinctions matter for recovery.

- pull_backup.py:113–141 in the parent ops directory checks the SSH result, receipt, nonzero size and digest before syncing the received file. A rejected stream may already have written staging bytes.
- artifact.py:152–173,204–254 downloads into staging and checks the bundle and wheels. Those checks concern content. They do not establish ownership of the job directory. In worker.py:319–338 handled failures during restarting enter reconciliation. Other handled deployment failures mark the job failed.
- host.py:418–441 checks a recovery guard's job ID before writing or removing it. This is deployment identity, separate from filesystem ownership. worker.py:431–440 records operator recovery only after a rollback failure and checks of the previous release and running version.

## Proposed Windows contract

1. **Identity.** Bind each private root to one provisioned user SID. Use the launching user's token user SID for a solo install or a dedicated account selected at service installation. Require the execution token user and object owner to match that expected SID. Never derive it from the target file. Separate Server data, backup repository, restore staging, worker state and Client grant roots. The backup receiver owns its repository. Transfers across identities require a separately approved protected handoff. A worker touching live data must use its approved owner or refuse.
2. **Access.** In this initial profile only the owner SID may receive access to private objects. Require a protected root DACL granting that SID full control with file and directory inheritance. Require owner-only full control on descendants, either directly protected or inherited solely through the verified private tree. Check explicit, inherited and inherit-only entries, including propagation to future children. Reject absent, null or empty DACLs, other trustees including groups, Administrators and SYSTEM, deny entries, conditional or unknown ACEs, and missing owner rights. No implicit service exception. Privileged OS takeover and compromise of the owner account are outside this boundary.
3. **Namespace.** Require persistent ACLs on a local volume. Validate ancestry from a trusted root. Reject rights permitting an untrusted principal to replace the tree or alter protection. Reject reparse points including junctions and symlinks at every private component, remote paths, alternate streams and ambiguous names. Require the expected object type and a single link on persistent private files. Existing POSIX release symlinks and temporary hard-link publication need separately reviewed Windows mechanisms. Protect configuration and executable integrity separately from private data.
4. **Order.** Check caller, trusted parent and existing targets before reading secrets, opening SQLite, acquiring a writable lock, stopping a service or mutating state. Create missing objects exclusively with a private descriptor at creation. Verify owner, DACL and object identity on handles before use. Cover temporary files, SQLite sidecars, archives, credentials, manifests, locks, jobs, guards and displaced copies. Prevent path substitution across checks, including SQLite path reopens. Revalidate at publication, restart, recovery and deletion. If identity stability cannot be guaranteed, refuse.
5. **Failure.** Refuse on missing identity, ACL query failure, unsupported host primitive or ambiguity. Never silently repair permissions or downgrade checks. Before publication preserve existing data and remove only verified new staging objects. After uncertain publication or interrupted cutover retain protected recovery evidence and block writes pending verified recovery. Report phase and stable category without raw paths, descriptors or credentials.

### Proposed acceptance on disposable Windows fixtures

| Case | Required observation |
| --- | --- |
| Owner-only fresh and reopened roots | Initial start and restart succeed. Inspect every created file and sidecar under load. A second ordinary account cannot list private contents, read, write, replace, delete or change permissions. |
| Snapshot, pull, check and restore | Validate source and destination separately, verify digest and SQLite integrity, restore to a fresh name and reopen. Wrong digest, existing target or sidecar leaves the target unchanged. Concurrent pulls admit one writer. |
| Worker and recovery | Exercise lock contention, job reload, unavailable endpoint, interrupted publication and rollback on a supported service implementation. No stop on failed preflight. Verify guard, database and sidecars after each interruption. |
| Wrong owner or grant | Test owner mismatch despite apparent access, direct or inherited read/write/delete rights for another SID, inherit-only grants, broad groups, null and empty DACLs, inaccessible descriptors and unsupported filesystems. Each must fail closed before protected use. |
| Namespace changes | Test ancestor junction, final symlink, external hard link, substitution between validation and open, parent delete-child access and changed ACL on restart. Verify no redirected write or unrelated deletion. |
| Client boundary | Reject exposed agent.json or profile directory before grant use. Verify Server snapshots exclude Client grants. |
| Release evidence | Run both Native migration nodes and the full release matrix at the implementation SHA. Retain failures and skips. Record Windows build, Python, storage type, account model and redacted outcomes independently of startup evidence. |

Terminology follows Microsoft's [security descriptors](https://learn.microsoft.com/en-us/windows/win32/secauthz/security-descriptors), [null and empty DACLs](https://learn.microsoft.com/en-us/windows/win32/secauthz/null-dacls-and-empty-dacls), [inherited ACEs](https://learn.microsoft.com/en-us/windows/win32/secauthz/automatic-propagation-of-inheritable-aces), [handle queries](https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-getsecurityinfo) and [reparse points](https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-points). See also [Python fcntl](https://docs.python.org/3/library/fcntl.html).
