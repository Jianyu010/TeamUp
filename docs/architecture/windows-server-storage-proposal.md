# Windows Server storage privacy

**Draft for [#492](https://github.com/Jianyu010/TeamUp/issues/492).** Source inventory at [6337dfb383306fe1543505d91c5236568b5f59fa](https://github.com/Jianyu010/TeamUp/tree/6337dfb383306fe1543505d91c5236568b5f59fa). Paths and lines refer to that revision. The [backup](../modules/server-backup.md) and [update worker](../modules/server-update-worker.md) contracts remain in force. The Windows policy below awaits review. It is the authoritative policy for
#492; [server-backup](../modules/server-backup.md#windows-host-492) summarizes
how snapshot, restore and migration follow it. The first supported path is a
solo, non-elevated install owned by the signed-in user. Service-account
provisioning is deferred until an elevated second-account test exists and is
not a supported path yet.

## Evidence and limits

Junfei reported two isolated starts in TeamUp Backend Design msg-64145. Windows 10.0.26300 x64, CPython 3.12.10, local wheel installation, Server and Core 0.4.12.dev36, loopback and an ephemeral port. Initial startup and restart on the same synthetic database each returned 200 for /v1/version and 401 for anonymous /v1/members/me. This covers local wheel startup only. Installer, service identity, ACL enforcement, backup, restore and updates remain unverified.

The earlier Windows release trace at f6fd6396 reached scripts/ops/snapshot_sqlite.py:62 in both Native migration nodes. Missing os.geteuid stopped the parent ownership check before publication. Native migration remains Invalid. The following inventory is a source review. No repeat startup or real data access was performed.

## Current checks and write order

### Server and adjacent data

- server/src/teamup_server/main.py:65–111 passes the database path to Collaboration. client/shared/core/src/teamup_core/collaboration.py:3176 opens SQLite and :9414 creates the private archive directory when needed. SQLite may create files at open or write time. These sites do not establish a Windows owner or DACL for the directory, database or sidecars.
- server/src/teamup_server/maintenance_notices/__init__.py:60–108,121–138 requires an effective UID, checks ancestry and parent ownership and write permissions, and inspects sidecars and the regular owner-only file. It creates a missing file exclusively with mode 0600 and checks again. Without geteuid this path raises MaintenanceNoticesUnavailable before creation.
- agent.json belongs to the Client. Under client/shared/src/teamup_client/, _designated.py:21–38,65–116 creates the authority directory and database before writing grants. Lines 147–160 check the directory, profile, pin and database on reopen. _room_runtime.py:20–35,45–51 creates and checks the room directory, locks the endpoint and, if needed, writes a temporary grant, links it into place and removes the temporary name. ipc.py:161–181 reads via private_file and validates grant shape and socket location. _local.py:26–91 checks type and symlinks on Windows without checking owner SID or DACL there. Type failure can follow creation. At this revision the designated Client separately required owner-only provisioning. `_designated.py` and `_room_runtime.py` were removed from `main` together with the archived Slack and Feishu experiment, so those two sites no longer exist.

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

### First use and verification

The following operation names describe proposed behavior only. No such CLI is delivered here.

- **verify** runs read-only under the expected identity. Inspect every path component, root, descendant, existing sidecar and discovery record. Reject incomplete enumeration, a changed object, an unsafe grant or an unsupported filesystem. Normal startup must verify before opening protected data. A missing root or one inheriting extra access requires explicit owner action. Startup must never repair it.
- **provision** runs offline under the intended owner, with an explicit target and a trusted, non-replaceable parent. Confirm the token SID first. For a missing root, create it exclusively with its protected owner-only descriptor in the creation call. For an existing empty root, require matching owner, stable identity, safe ancestry and exclusive control against concurrent mutation. Show the proposed change and require explicit confirmation before replacing the DACL on that root alone. Refuse if emptiness cannot be guaranteed. Never take ownership.
- For a nonempty tree allow only a fully verified no-op. Refuse unverified contents without recursive changes. A separate reviewed migration must handle populated legacy roots. After creation or change reopen and verify before returning success. On failure block use and require inspection. Record the operation, time, root identifier, change category (created, DACL replaced, unchanged or refused) and verification outcome in a protected audit log. Never log grant contents, raw paths or descriptors.

### Windows primitives and inheritance

Proposed dependency: Python ctypes calling Windows Advapi32 for token and descriptor operations, including [SetSecurityInfo](https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-setsecurityinfo) for the approved empty-root change. Use explicit signatures, checked return values, deterministic handle and descriptor cleanup, and fail closed if the APIs are unavailable. No pywin32 dependency is proposed. A descriptor query alone provides no synchronization.

Require both file and directory inheritance on every verified SQLite parent, with propagation to nested children. SQLite creates its own -wal, -shm and -journal files. Each must inherit the owner-only DACL at creation from that parent. Verify the parent before any SQLite open and check existing sidecars before reuse. Reject suppressed propagation or foreign grants. A later chmod or ACL rewrite cannot establish privacy at creation.

### Local command endpoints

At this revision client/shared/src/teamup_client/_local.py:95–111,269–286,306–352 checks loopback addresses, opens a local TCP port and uses a transport token. Loopback alone does not identify a Windows SID. The Client profile grant is a separate binding check. The update worker currently uses a Unix socket.

For a future Windows implementation, require distinct local named pipes for the worker and Client control endpoints. Keep the owner SID policy above for each pipe. Supply an explicit owner-only DACL at creation, reject remote clients with PIPE_REJECT_REMOTE_CLIENTS and acquire the first instance using FILE_FLAG_FIRST_PIPE_INSTANCE. Keep the first instance alive while serving. Refuse a collision before publishing discovery information. Never attach to, remove or reuse a pre-existing endpoint. Restrict client rights to the individual data and security-query rights needed, excluding instance creation. Preserve operation and binding authorization after transport authentication.

Publish a fresh unpredictable instance name only after successful creation, via the verified private root. Check the current discovery record and the pipe object's owner and DACL. These checks cannot establish the identity of the process at either end of the connection.

On every connection, both sides must verify the peer before exchanging credentials or commands. The client uses [GetNamedPipeServerProcessId](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getnamedpipeserverprocessid) and the server uses [GetNamedPipeClientProcessId](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getnamedpipeclientprocessid) on the connected pipe. Each side must bind the result to the live peer process, read its process token's user SID and compare it with the independently provisioned SID for that peer. A PID alone is insufficient. Reject the connection and close the handle on either side's failure, including a stale record, SID mismatch, inaccessible token, process exit or unresolved PID reuse. Never dispatch a command on an unverified connection.

Withdraw discovery before closing on shutdown. A foreign process may reserve a guessed name and cause refusal. It must never be accepted as the service. No silent fallback to an unauthenticated port. See [CreateNamedPipe](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-createnamedpipea) and [pipe access rights](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights).

### Proposed acceptance on disposable Windows fixtures

| Case | Required observation |
| --- | --- |
| Provision and verify | Start refuses an empty owner directory inheriting SYSTEM or Administrators access. Verify leaves it unchanged. Explicit provision protects it, records the change and permits verify and start. Repeat provision makes no change. Refuse a populated unverifiable tree, owner mismatch or concurrent insertion without altering descendants. |
| IPC isolation | The owner can connect with a valid grant. Reject an invalid binding. A second account cannot open the live pipe or add an instance. Force a first-instance collision and stale discovery in isolation. Startup refuses the collision and no secret or command reaches a substitute. Reject remote access. |
| Peer identity | With a valid pipe descriptor, test a wrong server SID and a wrong client SID separately. Repeat with token lookup denied and peer replacement during verification. Each case must close the connection without credential disclosure or command execution. Reconnect and verify both peers again. |
| SQLite creation during use | Exercise WAL and rollback journal modes separately. While writes are active inspect newly created -wal, -shm and -journal files for owner-only inherited access. A second account cannot open them. With child inheritance disabled refuse before SQLite creates a sidecar. |
| Owner-only fresh and reopened roots | Initial start and restart succeed. Inspect every created file and sidecar under load. A second ordinary account cannot list private contents, read, write, replace, delete or change permissions. |
| Snapshot, pull, check and restore | Validate source and destination separately, verify digest and SQLite integrity, restore to a fresh name and reopen. Wrong digest, existing target or sidecar leaves the target unchanged. Concurrent pulls admit one writer. |
| Worker and recovery | Exercise lock contention, job reload, unavailable endpoint, interrupted publication and rollback on a supported service implementation. No stop on failed preflight. Verify guard, database and sidecars after each interruption. |
| Wrong owner or grant | Test owner mismatch despite apparent access, direct or inherited read/write/delete rights for another SID, inherit-only grants, broad groups, null and empty DACLs, inaccessible descriptors and unsupported filesystems. Each must fail closed before protected use. |
| Namespace changes | Test ancestor junction, final symlink, external hard link, substitution between validation and open, parent delete-child access and changed ACL on restart. Verify no redirected write or unrelated deletion. |
| Client boundary | Reject exposed agent.json or profile directory before grant use. Verify Server snapshots exclude Client grants. |
| Release evidence | Run both Native migration nodes and the full release matrix at the implementation SHA. Retain failures and skips. Record Windows build, Python, storage type, account model and redacted outcomes independently of startup evidence. |

Terminology follows Microsoft's [security descriptors](https://learn.microsoft.com/en-us/windows/win32/secauthz/security-descriptors), [null and empty DACLs](https://learn.microsoft.com/en-us/windows/win32/secauthz/null-dacls-and-empty-dacls), [inherited ACEs](https://learn.microsoft.com/en-us/windows/win32/secauthz/automatic-propagation-of-inheritable-aces), [handle queries](https://learn.microsoft.com/en-us/windows/win32/api/aclapi/nf-aclapi-getsecurityinfo) and [reparse points](https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-points). See also [Python fcntl](https://docs.python.org/3/library/fcntl.html).

## Database-lifetime guard (#492 implementation)

The Server supplies a platform-neutral guard factory to `Collaboration`; Core
owns exactly one acquired guard for the Collaboration lifetime and no Windows
code enters Core. The guard is acquired before the first path resolution or
SQLite open and is released once, after new opens stop and active connections
drain. A drain timeout is reported and the guard stays held until process exit.

`GuardedStorage` exposes the verified path, identity, `verify()`, and `close()`.
On Windows it holds the database file open with real read access,
`FILE_SHARE_READ|FILE_SHARE_WRITE` and no `FILE_SHARE_DELETE`, so rename,
delete and replacement fail while the guard lives. Acquisition validates the
original path components before resolving, rejects reparse points and unsafe
ancestors, verifies owner, rights, inheritance, single link and file identity,
and covers zero-connection gaps.

An ancestor folder is refused as `private_path_acl_unsafe` when its owner is
not trusted, or when an allow entry of any type (plain, object, conditional or
conditional object) gives an account that is not trusted a right to change it
([#752](https://github.com/Jianyu010/TeamUp/issues/752)). The rule is a list of
trusted accounts, not a list of broad groups, so a group nobody thought of is
refused too. A condition is not evaluated, so a conditional grant counts as a
grant. Deny, audit and alarm entries are ignored and never offset a grant. An
entry of any other type is refused, because it cannot be shown to grant
nothing.

- **Trusted accounts.** The account the process runs as; `SYSTEM` (`S-1-5-18`)
  and `Administrators` (`S-1-5-32-544`), which can take any folder whatever its
  entries say; `TrustedInstaller`
  (`S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464`), which
  owns the operating system's folders; and the placeholders `CREATOR OWNER`
  (`S-1-3-0`) and `OWNER RIGHTS` (`S-1-3-4`). `CREATOR OWNER` names whoever
  creates a child. Below the root of a volume only a trusted account may
  create one. At the root of a volume others may add a folder, and such an
  entry then gives them rights to what they create, not to a folder that is
  already there; every folder on the path is judged by its own owner and
  entries. `OWNER RIGHTS`
  names the folder's owner, who may rewrite the entries with or without it.
- **Owner.** The owner of each ancestor must be the account the process runs
  as, `SYSTEM`, `Administrators` or `TrustedInstaller`. An owner may rewrite
  the entries whatever they say, so any other owner is refused, with the same
  category. The two placeholders are never a real owner and are refused as
  one. An ancestor whose owner cannot be read is refused as
  `private_path_acl_unavailable`.
- **No entries.** An ancestor whose DACL is present and empty grants nothing
  to anyone and passes the entry rule. Its owner can still rewrite it, which
  is why the owner rule applies to it like any other.
- **Everyone else is refused**, whether a group or a single account. That
  includes Everyone, Authenticated Users, Users, Guests, Domain Users,
  INTERACTIVE, NETWORK, BATCH, SERVICE, ANONYMOUS LOGON, LOCAL SERVICE,
  NETWORK SERVICE, ALL APPLICATION PACKAGES, another user's account, and an
  administrative group that is named directly instead of through
  `Administrators`, such as Domain Admins.
- **Rights to change a folder.** Add a file (`0x2`), add a subfolder (`0x4`),
  delete a child (`0x40`), delete (`0x10000`), change the entries (`0x40000`)
  and take ownership (`0x80000`). A generic right counts as the file rights
  Windows maps it to when it checks access: `GENERIC_ALL` (`0x10000000`) as all
  of them and `GENERIC_WRITE` (`0x40000000`) as add a file and add a subfolder.
  `GENERIC_READ` and `GENERIC_EXECUTE` map to no right in this list. Reading
  and traversing are allowed to anyone, as on `C:\Users`. The two remaining
  bits an entry can carry, `ACCESS_SYSTEM_SECURITY` (`0x01000000`) and
  `MAXIMUM_ALLOWED` (`0x02000000`), are not change rights: the first concerns
  the audit list and needs a privilege, and the second is only meaningful in a
  request.
- **Inherit-only entries count like any other.** Such an entry does not apply
  to the folder that carries it. It applies to folders created in it later and
  to existing ones when inheritance is applied again, and the check sees the
  path at one moment only. Windows keeps generic rights unmapped on these
  entries, so this is where a stored generic right is expected.

**Ancestors come before the root.** The ancestors are checked first, and the
private root or file itself only when they all pass. So
`private_path_owner_mismatch` means that the ancestors are trusted and the
root or file belongs to an account other than the one the process runs as,
for example a root created from an elevated prompt and owned by
`Administrators`. A root that belongs to another user inside a folder that
user owns or can change is reported as `private_path_acl_unsafe` for that
folder: to this process the folder is not trusted, whoever owns the root.
Before the owner and trusted-account rules such a tree passed the ancestor
check and was reported as `private_path_owner_mismatch`; both categories
refuse it, and `verify` names the folder and the account.

**The root of a local volume has a rule of its own**
([#767](https://github.com/Jianyu010/TeamUp/issues/767)). The root is the last
ancestor of every path, and it is inspected like the others: its owner, its
entries, and the refusals below for a missing DACL, an unreadable one and a
reparse point. For the root directory of a local volume only the list of
rights differs. The rule for an ancestor cannot be applied to such a root
unchanged, because Windows itself lets
ordinary users add to one: the root of the system drive gives Authenticated
Users "add a subfolder", and Modify on what is created there. The ancestor
rule would therefore refuse every path on the system drive of every machine.
The roots of other volumes carry similar entries; the Windows tests print what
the roots of the machine they run on really carry.
What has to hold at the root is narrower: nobody outside the trusted accounts
may move or remove the folder that is already there, or rewrite the root's
protection.

- **Refused at the root of a volume**, for an account that is not trusted: delete a child
  (`0x40`), change the entries (`0x40000`) and take ownership (`0x80000`), and
  so `GENERIC_ALL` and full control, which include them. Delete-a-child on a
  folder lets its holder rename or delete anything directly in it, whatever
  the child's own entries say, so the first folder on the path could be moved
  aside and another put in its place. The other two let their holder grant
  themselves that right. This is the state of a volume whose root was opened
  up, for example `Everyone:(OI)(CI)(F)` on a legacy or removable NTFS volume.
- **Owner.** The same rule as for any ancestor: the account the process runs
  as, `SYSTEM`, `Administrators` or `TrustedInstaller`. An owner may rewrite
  the entries whatever they say.
- **Tolerated at the root of a volume only**: add a file (`0x2`), add a subfolder (`0x4`)
  and delete (`0x10000`), and so `GENERIC_WRITE` and Modify (`0x1301BF`), which
  hold no right from the refused list. Adding a name cannot replace a folder
  that exists, since Windows refuses a second entry with the same name. A
  folder that another account planted before the private root was made is
  caught lower down: `provision` creates the root exclusively and fails if
  the name is taken, and every folder below the drive root is still held to
  the full ancestor rule (trusted owner, no change right for anyone else) or,
  for the private root itself, to the owner-only rule. Delete on the root is
  the right to delete the root folder itself, and Windows does not delete or
  rename the root directory of a volume.
- **Which roots these are.** Only a root that Windows itself reports as the
  mount point of a volume: the root is written with a drive letter, as in
  `D:\`, and `GetVolumeNameForVolumeMountPointW` returns a volume for it. Any
  other root is not known to be one that cannot be renamed, so it is held to
  the full ancestor rule, add and delete rights included. Some of these are an
  ordinary folder under another name, which a holder of delete can rename: a
  letter made with `subst` for a folder, a letter mapped to a network share, and a share
  root such as `\\server\share\`. Others may be a volume written in a form
  that is not looked up: a root in the `\\?\` form, and the root of a path with
  no drive letter, such as `\TeamUp\teamup.sqlite3`. And a local volume that is
  not registered with the Windows Mount Manager, as some disk drivers create,
  has a letter but no volume name, and gets the stricter rule or is refused:
  this is a known limit, and was not tested. A `subst` letter for the root of
  a volume, such as `N:\`, is that root, and Windows reports the volume for
  it, so the rule for a volume applies. The stricter rule refuses the default entries of a system
  drive, so a path must name its drive letter in the plain form to be accepted
  there.
- **When Windows cannot answer.** Only `ERROR_INVALID_PARAMETER` (87) means
  that the root is not a mount point, and the full ancestor rule applies. Any
  other error means that the question was not answered, for example
  `ERROR_FILE_NOT_FOUND` (2) for a letter that is not in use. The path is then
  refused as `private_path_acl_unavailable` for that root, as when its DACL
  cannot be read, and no account is blamed. The effect is also the same as for
  an unreadable DACL: a command or a start is refused, and a serving Server
  treats it as a failed storage check, which stays final until restart.
- **What was observed** on Windows Server 2025 (10.0.26100), elevated and with
  a filtered token: the call returns a volume for NTFS, ReFS, Dev Drive and
  FAT32 volumes on a drive letter, and for a `subst` of a volume root. It
  fails with 87 for a `subst` of a folder or share, a mapped letter and a
  share. The default roots of NTFS, ReFS and Dev Drive volumes pass the rule
  above. A FAT32 root has no DACL and is refused as
  `private_path_acl_unavailable`. The Microsoft documentation lists no error
  codes for this call, so other releases may differ; an unlisted code refuses.
- **Everything else is as for an ancestor.** The same trusted accounts, each
  entry judged alone, a conditional grant counted as a grant, deny entries
  ignored, an unknown entry type refused, and an inherit-only entry counted
  like any other. Counting inherit-only entries is stricter than the argument
  above needs, and no default root carries an inherit-only entry that gives an
  untrusted account one of the three refused rights, so no exception is made
  for them.

**Compatibility.** Before this rule the root was never inspected, neither
its owner nor its entries: a private root directly under a drive root got no
ancestor check at all, and a root that lets other accounts rename its
children went unnoticed for every path on the drive. A Server whose storage
is on a drive with such a root ran before and is refused now, at start-up and
by `provision`, `verify`, snapshot and restore alike, as
`private_path_acl_unsafe`. The data is not touched. One real case is a root
owned by `NETWORK SERVICE` (`S-1-5-20`), an account that many unrelated
services share: its owner can give itself the right to rename the first
folder on the path. `teamup-server verify --path <storage root>` names the
drive root and the account, and its line then begins, for example,
`private_path_acl_unsafe: folder D:\ is owned by S-1-5-20 (NT AUTHORITY\NETWORK SERVICE)`.
`icacls D:\` shows the entries, and `(Get-Acl D:\).Owner`, in PowerShell only,
the owner. The operator's remedies, safest first:

1. Move the storage to a location whose ancestors all pass, such as
   `%LOCALAPPDATA%\TeamUp-Server`, by the migration steps in the
   [operator guide](../modules/server-backup.md). This changes nothing for
   other programs. A deployment with a recorded `artifact_path` cannot be
   moved yet.
2. For an untrusted owner, give the root to Administrators from an elevated
   prompt: `icacls D:\ /setowner *S-1-5-32-544`, or `takeown /F D:\ /A` when
   that is denied. Both change the root alone, and no entry.
3. For an entry that gives an untrusted account a refused right, remove the
   entry, last and with care. `icacls D:\ /remove:g *<SID>` takes away every
   grant of that account on the root, and the change reaches existing files
   and folders that inherit from it, so other programs on the drive can lose
   access. When it is the only entry, as with `Everyone` full control,
   `icacls` refuses to remove it, because nobody could open the drive
   afterwards. So trusted access is
   granted first: full control for `SYSTEM` and `Administrators`, and read and
   execute for the account the Server runs as, which has to read the owner and
   entries of the root and does not hold the rights of `Administrators` when it
   runs unelevated. That read grant is inheritable, so it also reaches what is
   on the drive, and it is needed only when no remaining entry, such as read
   for `Users`, already lets that account read the root. The guide gives the commands.

Accounts are given as SIDs, because their names differ between language
editions of Windows; `icacls` takes a SID with a leading `*`. TeamUp never
changes the owner or the entries itself.

The same change reaches a Server whose path starts from a root that is not a
volume: a `subst` or mapped letter, a share, the `\\?\` form, or no drive
letter at all. That root was not inspected either, and is now refused when it
gives an untrusted account any right to change a folder. For
`\TeamUp\teamup.sqlite3` on a default system drive this is always so. The
remedy is to write the path with the drive letter of its volume, as in
`C:\TeamUp\teamup.sqlite3`, not to change the entries of the system drive.

Limits that remain. A root that is not a volume is judged as an ordinary
folder, but the folder behind a `subst` letter or a share, and that folder's
own ancestors, are not looked up. A volume mounted in a folder is never
reached, because the mount point is a reparse point and is refused as one. A
path that is not absolute has no root to inspect and is checked up to its
first component only, as before. The account the process runs as is read
once before the walk; if Windows cannot give it, the refusal is
`private_path_acl_unavailable` and names no folder.

An ancestor, the root included, with no DACL is refused:
as `private_path_acl_unavailable` when Windows returns no DACL at all, and as
`private_path_acl_unsafe` when the descriptor says none is present. An
ancestor that is missing, or whose attributes or DACL cannot be read, is
refused as `private_path_acl_unavailable`, and one that is a reparse point as
`private_path_reparse`.

Folders under a user's own profile, such as `%LOCALAPPDATA%`, pass when the
Server runs as that user: Windows gives their ancestors entries for that user,
`SYSTEM` and `Administrators`, and read-only entries for Users and Everyone on
`C:\Users`. `C:\ProgramData` does not pass, because Windows lets Users add
files and folders there
([#662](https://github.com/Jianyu010/TeamUp/issues/662)), so the documented
solo location is `%LOCALAPPDATA%\TeamUp-Server`. It is not
`%LOCALAPPDATA%\TeamUp`: that folder is the native Windows Client's default
profile folder, which holds `client.json` and the Client's socket and grants
`SYSTEM` and `Administrators` access, so it can be neither provisioned as a
fresh root nor kept owner-only.

**What a refusal says.** Every refusal has a stable category, and that is all
a database-opening command, an API response, a maintenance notice or a log
line carries. `provision` and `verify` add the cause to the category on their
own standard error when an ancestor is refused: the ancestor folder, and for
an owner or an entry the account's SID, with its name when
`LookupAccountSidW` returns one, followed by one sentence that gives the
remedy: another location for the storage first, then a trusted owner, or the
guide's steps for removing the account's right. When the folder is a root that
was held to the full ancestor rule because it is not known to be a volume, the
sentence differs: it says so, asks for a path with the drive letter of a local
volume, and says not to change the permissions of that root. The entry it
names may be one that Windows itself puts on every system drive. When Windows
did not answer whether a root is a volume, the line says so and gives the
Windows error number. That call may ask a domain controller about a
domain account, so it is made only while one of these two commands builds its
error line, never while the Server checks storage. For example
`private_path_acl_unsafe: folder C:\Data can be changed by S-1-5-4 (NT AUTHORITY\INTERACTIVE). Move the storage to a folder whose parents all pass. Removing that account's right instead can lock others out of the folder; read docs/modules/server-backup.md first.`
These two commands are run by the operator, at a terminal, on a path the
operator typed; the folder is a parent of that path, an entry's SID is already
readable with `icacls <parent>` and the owner with `(Get-Acl <parent>).Owner` in PowerShell,
so nothing is disclosed that the operator cannot see. When the Server refuses
to start with the bare category, `teamup-server verify --path <storage root>` prints
the cause. An untrusted owner is put right with
`icacls <parent> /setowner <account>`.
The cause is never stored and never sent to a client. A caller that matches a
refusal must compare the category, not the whole line.

Checks run before every SQLite open, before the first statement, before a write
begins and immediately before COMMIT inside the rollback scope. A failure rolls
back; no check after COMMIT may turn a committed write into an error. Sidecars
are verified before open, and a newly created sidecar must inherit the private
parent. A sidecar that vanishes or is delete-pending is treated as absent. A
sidecar deleted without POSIX delete semantics while another handle still has
it open stays visible under its name, and opening it fails with access denied
until that handle closes. The open is retried for at most one second
(`SIDECAR_RETRY_SECONDS`, [#630](https://github.com/Jianyu010/TeamUp/issues/630)):
a name that goes away in that time counts as absent, and one that is still
refused afterwards fails storage closed as `private_path_type`. Any other
failure to open is not retried. This fail-closed behavior is an accepted NTFS
assumption, not a recovery guarantee.

Only a definite "not found" from Windows, `ERROR_FILE_NOT_FOUND` (2) or
`ERROR_PATH_NOT_FOUND` (3), when the sidecar is opened or its name is looked
up, means that a sidecar is absent
([#819](https://github.com/Jianyu010/TeamUp/issues/819)). Any other error
leaves it present, and it is refused. When an opened sidecar fails its check,
Windows is asked whether the file is being deleted, and only a yes makes it
absent. If that question fails too, the refusal stands.

The same rule decides, before any check, whether there is a file to check
([#844](https://github.com/Jianyu010/TeamUp/issues/844)). `private_paths`
publishes it as `name_is_absent(path)`: true only for a definite "not found",
false when anything has the name, a dangling link included, and otherwise a
`PrivatePathError` with the category `private_path_type`. The snapshot tool
asks it about the source, the destination, the destination's sidecars and its
own staging file, and the maintenance-notice store asks it about its database.
The Windows setup check asks it about the database before it spends the one-use
marker, and about a sidecar left beside a database it creates, which it refuses
as `private_path_sidecar` when the look fails.
`os.path.exists`, `os.path.lexists` and the `Path` methods must not decide
whether a check runs, because they also answer "no" when the look itself
failed. Two callers cannot import `private_paths`: the POSIX branch of the
snapshot tool, where only `FileNotFoundError` means absent, and
`check_windows_migration.py`, which runs with an older release installed and
reports a journal or WAL it cannot look at as `inconclusive_journal` or
`inconclusive_wal`.

**Unsafe or unanswered.** A refusal also says which of two kinds it is, in the
boolean `PrivatePathError.unanswered`
([#809](https://github.com/Jianyu010/TeamUp/issues/809)). It is decided where
the Windows call fails, by the error number of that call, and it is true only
for these errors, which say that Windows lacked the resources to answer:

| Resource | Errors |
| --- | --- |
| Memory | `ERROR_NOT_ENOUGH_MEMORY` (8), `ERROR_OUTOFMEMORY` (14), `ERROR_COMMITMENT_LIMIT` (1455) |
| System resources | `ERROR_NO_SYSTEM_RESOURCES` (1450), `ERROR_NONPAGED_SYSTEM_RESOURCES` (1451), `ERROR_PAGED_SYSTEM_RESOURCES` (1452) |
| Quota | `ERROR_WORKING_SET_QUOTA` (1453), `ERROR_PAGEFILE_QUOTA` (1454), `ERROR_NOT_ENOUGH_QUOTA` (1816) |

Every other refusal is unsafe: access denied, a missing file or folder, an
error that is not listed, a failure without an error number, and an answer that
breaks a rule. When two questions about one sidecar fail, the unsafe one
counts. The kind is independent of the category, which does not change, and it
carries no path, account or error number. Both kinds refuse alike: an
unanswered check is never a pass, and it too stays final until restart.

### Held connection while serving

This applies on every platform. SQLite checkpoints and deletes the WAL when the
last connection to a database closes. Requests open and close their own
connections, so without another open connection each one pays that cost
([#661](https://github.com/Jianyu010/TeamUp/issues/661)).

- **Owner and lifetime.** While the Server serves, `Collaboration` holds one
  idle connection. Command-line tools never hold one.
- **Opening.** It uses the same verified open as a request connection. It reads
  the schema once, because SQLite opens the WAL on the first read. The result is
  read to the end and the cursor closed, so the connection holds no transaction
  or snapshot that could stop a checkpoint. If the database is busy, the Server
  serves without the connection and the next maintenance pass tries again.
- **Use.** No request uses it. Every check above still runs for each request.
- **Release.** It closes after active transactions drain and before the storage
  guard is released. A stop reports success only after both are done, even when
  another thread is releasing them. If it times out during that release, a later
  stop can still succeed. If a release fails, in either thread, the stop reports
  failure and the Server exits with code 5. So do the one-shot commands
  `accounts`, `reconcile-restore` and `rotate-sync-generation`, whose own work is
  already done by then. A release that never returns cannot hold the stop open:
  the Server closes in a background thread, waits at most 35 seconds for it, and
  then exits with code 5 without waiting for that thread. A clean stop still
  leaves no WAL.
- **Exit status of a stop.** Code 5 is the same on every platform, whichever
  signal asked for the stop, and the log says why
  ([#837](https://github.com/Jianyu010/TeamUp/issues/837)). The process ends at
  once, even while a request is still stuck in the storage. A committed write
  stays and the unfinished one is rolled back at the next start. After a clean
  stop the process ends as the signal itself would end it: by `SIGTERM` or
  `SIGINT` on POSIX, with code 3 after Ctrl+Break on Windows. systemd therefore
  shows a clean `systemctl stop` as inactive and one with code 5 as failed. A
  second Ctrl+C while requests are still finishing skips the orderly close of
  the storage, and such a stop never reports code 5.
- **Storage failure.** A failed storage check, or SQLite failing to create a
  connection to guarded storage, stays final until restart, and the held
  connection closes with the guard. `SQLITE_BUSY` and `SQLITE_LOCKED` are never
  storage failures.
- **Checkpoints.** After a write, the next maintenance pass that leaves no sweep
  work due runs one `PASSIVE` checkpoint. Passes that repeat at once to clear a
  backlog don't checkpoint, so there is at most one per 15-second interval. A
  backlog that lasts gets one a minute. The checkpoint runs without the write
  lock, because `PASSIVE` waits for no reader or writer. The
  Server logs a warning with a running count when a checkpoint leaves frames in
  the WAL, and when one takes longer than a second.
- **Recovery.** Each commit is still flushed to the WAL before it is
  acknowledged, so a crash loses nothing. Committed data now stays in the WAL of
  an idle Server until the next checkpoint. Startup refuses a WAL whose damaged
  header would hide those commits, on every platform. Damage to later frames,
  or a missing WAL, is not detected. See
  [Damaged WAL header](../modules/server-backup.md#damaged-wal-header-554).

For Windows solo setup, `serve` and `accounts create` may initialize a missing
database only under a verified private root. Other account commands,
`rotate-sync-generation` and `reconcile-restore` require an initialized TeamUp
database. A missing prior deployment is never silently initialized. A
one-use first-setup marker is written only by `provision` on a fresh root,
and is created readable and writable by its owner alone (mode 0600 on POSIX),
whatever the system's default permissions are; provision never re-arms an
existing root. On Linux and macOS a folder from an earlier version can have a
marker that others can read; `verify` refuses it until the owner runs
`chmod 600 <root>/.teamup-first-setup`. `provision --for-migration` creates
a fresh root without a marker for an explicit migration. Before creating a
missing database, `serve` and `accounts create` consume the marker exclusively
and durably; a missing database with no marker is refused. Only new empty
database creation requires a marker; restore and migration may populate a
marker-free root. If a marker exists, restore and migration consume it durably
before populating, or refuse. A leftover marker is consumed before opening an
existing database; if consumption cannot be confirmed, refuse. Tests:
simultaneous first starts, consumption failure, copy then loss before first
start, provision/copy/start/stop/remove/restart, and restore into marker and
marker-free roots.

An existing empty or incomplete file is refused and preserved for inspection,
with recovery documented to a fresh path. A zero-length existing main is
refused before any SQLite open, whether or not a WAL exists. An existing
nonempty database is inspected through SQLite in guarded `mode=ro` before it
is opened for use; `immutable=1` is never used. One open comes earlier: when
the WAL header is unreadable, the WAL header inspection described below asks
SQLite for its frame count through a `mode=rw` connection that never
checkpoints or deletes the WAL on close. Storage is verified before and after
that inspection, as for every other open. A busy or locked inspection is
`private_path_database_busy`; another SQLite inspection failure (failed open,
I/O or corruption error) is `private_path_database_unreadable`; a readable
database whose schema is not a recognized TeamUp schema is
`private_path_database_uninitialized`. No recognized schema plus a
nonempty WAL yields `database_uninitialized_with_wal`, and both files stay
together. Before that inspection, and before any other SQLite open, a WAL
whose damaged header would hide committed data is refused with
`database_wal_header_damaged`, and both files stay as they are. If that
check cannot finish it uses the busy and unreadable categories above. A
missing or empty main file beside a nonempty WAL is refused with
`database_uninitialized_with_wal`, with or without the guard. Under the
guard two refusals still come first: `private_path_database_missing` for an
absent main that the open may not create, and the zero-length refusal stated
above. The check's frame count comes from a SQLite connection, so if another
process empties the main file during the check SQLite may remove the WAL; the
open is then refused with `database_replaced_during_inspection` and nothing
is initialized, unless the main file is again the same nonempty file when the
check looks: same device and inode number, or merely nonempty where the
volume reports no file index. A main file truncated and rewritten in place
within that instant, or recreated under a reused inode number, cannot be told
from a live connection's clean close, which also rewrites the main file, and
the open goes ahead without the WAL's contents. Beside a live connection the
check's passive checkpoint may copy committed WAL frames into the main file;
otherwise the check writes neither file, and it never truncates or deletes
the WAL itself. Copying a file over a database path in place is unsupported
([Damaged WAL header](../modules/server-backup.md#damaged-wal-header-554)).
That check finds header damage only: a visible schema is still no guarantee
that every later frame was recovered. Byte comparisons are
refusal-test evidence, not a recovery mechanism. Older supported schema
versions count as initialized and still upgrade; fold databases are refused.

The offline migration checker requires a cleanly stopped database with all
writers stopped through the copy. It refuses a missing or zero-length main
before any SQLite open. A nonempty WAL or any rollback journal stops the
migration in v1 even if a disposable copy recovers; the checker returns an
explicit inconclusive result (exit 2). In that uncertain state it never opens
the originals. A 0-byte `-wal` and a `-shm` left by a clean
read-only check may remain in place; they are neither copied nor deleted. The
checker never reports safe from uncertain sidecar state and never deletes a
sidecar. Seeing a schema alone cannot prove the absence of archive paths, so
it covers an archive path that is only in a valid WAL and the damaged-WAL case
with an archive record.

Publication holds the verified destination parent throughout. The staged
identity is recorded before the SQLite guard is released and compared after
reacquisition; the reacquired handle revalidates and performs the
non-replacing rename. Cleanup removes only verified staging objects. A
pre-publication failure leaves no partial destination; after the rename, an
unconfirmed destination is retained and automatic retry is prohibited. When
publication succeeded but staging cleanup then failed, keep exit 0, print no
success text on stdout, and print one path-free stderr warning that private
staging was retained; an unconfirmed publication stays exit 4 and prints the
same warning. A pre-publication failure keeps its original error. Stable
exit results: `published_unconfirmed` is exit 4 and is propagated unchanged by
restore; `shutdown_drain_timeout` is exit 5, and so is a release that never
returns, after the Server waited at most 35 seconds for it. For exit 4, inspect the
destination and do not retry automatically; for exit 5, stop writers and
retain protection until process exit. The source read and the separate
maintenance-notice store use their own guards. POSIX remains unchanged.

Tests: exclusive creation and reuse; handle transition; post-rename failure;
parent-directory change; simultaneous Server and `accounts` access;
snapshot/restore to fresh destinations; sidecar creation, cleanup and recovery;
pre-commit crash with refusal and byte preservation, distinguished from a
permission change immediately before COMMIT that must roll back; shutdown
during a transaction; staging replacement; check then copy then start with an
empty WAL and SHM left in place; crash after the first schema commit but
before checkpoint; empty
main plus unrecoverable WAL; archive path only in a valid WAL; marker
consumption and missing-database restart; refusal before mutation when
stability is unavailable. Record the filesystem, Windows build, Python and the
owner-only threat model.
