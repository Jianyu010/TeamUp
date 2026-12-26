# Server update worker

[Deployment issue #221](https://github.com/Jianyu010/TeamUp/issues/221) defines the host-side update. The worker owns deployment jobs and runs as a separate supervised process. Collaboration and the Admin Console authorize and submit operator requests. The worker checks the target against the trusted release catalog and executes the fixed host configuration. The maintenance notice module owns notice writes.

## Local contract

Run `python -m scripts.ops.server_update serve --config /absolute/config.json`. Configuration is installed by a host operator. The worker is opt-in and listens on a private Unix socket with mode 0600. Use the Server's OS identity for both processes. Protect the configuration, state, releases, and socket directory against writers outside the deployment boundary. The Admin Console's authorized Server process is the normal caller. Local access as the same OS identity carries the same authority.

Each socket connection accepts one UTF-8 JSON object terminated by a newline and returns one JSON object terminated by a newline. The operation names and request fields are as follows.

| Operation | Fields | Result |
| --- | --- | --- |
| `catalog` | None | `{"releases":[...]}` with host-target Server assets in the release feed's format |
| `submit` | `job_id` (canonical lowercase random UUID), `expected_version`, `release` (`version`, `commit`, `sha256`) | `{"job":{...}}` |
| `status` | Optional `job_id`, omitted for the latest job | `{"job":{...}}` or `{"job":null}` when there is no latest job |

A request includes `operation` and exactly the listed fields. A receipt contains `job_id`, `state`, `release`, `previous_version`, `observed_version` and `failure`. The last two fields are nullable. States progress through `queued`, `staging`, `planned`, and `restarting`. The terminal states are `completed`, `failed`, `rolled_back`, and `rollback_failed`. `observed_version` reflects the live loopback version response when available. `failure` is a short code, with process diagnostics directed to the host journal.

An error returns `{"error":"<code>"}`. Codes are `bad_request`, `unknown_target`, `stale_version`, `job_conflict`, `busy`, `not_found`, and `unavailable`. The worker durably records accepted submissions before replying. The same UUID, exact release identity, and expected version return the original durable job. Changing either bound value under the same UUID fails. Only one job can change the installation at a time. The expected running version protects against confirmation from an older Console view. An update must name a version strictly newer than the running build. A final release sorts after development builds with the same base version. Status and idempotent retries use local state and remain available when the catalog is unreachable.

## Release artifact

The production catalog is the [TeamUp release feed](https://jianyu010.github.io/TeamUp/releases/v1.json). An operator may instead install a trusted local copy. The catalog limits requests to exact release version, full commit and SHA-256 identities for the configured Linux host architecture. The worker verifies download size and SHA-256. URLs must name the canonical public release asset, such as `https://github.com/Jianyu010/TeamUp/releases/download/v0.3.2/teamup-server-0.3.2-linux-x86_64.tar.gz`. A configured local mirror addresses the same asset by its canonical basename and applies the same verification.

The gzip tar archive contains `manifest.json` and a `wheelhouse/` of wheels, including the Server wheel. The manifest specifies `schema_version` (1), `version`, `commit`, `platform` (`linux`), `architecture` (`x86_64` or `arm64`), `python` (CPython major.minor), and `server_wheel` (basename in the wheelhouse). The publisher supplies the Server wheel from the identified commit and the dependency wheels pinned by the lockfile for the target environment. The installer verifies manifest identity, Python and wheel compatibility. It installs only the explicit wheels in the verified bundle using isolated offline installer settings, then checks dependency consistency. The bundle producer's `package` subcommand accepts the prebuilt wheel and wheelhouse.

## Host lifecycle and recovery

`install_root/current` is an existing symlink to a release directory under `install_root/releases`. Each release contains `.venv/bin/teamup-server`. An operator configures the live database, exact service stop and start arguments, and the local version URL. The worker installs in a fresh job-specific release directory, starts the candidate on loopback against an isolated online snapshot and verifies its reported version. It writes the notice using the [maintenance notice contract](server-maintenance-notices.md) and waits until the announced start before stopping the service. The stop command must wait for the service to exit. After verifying the listener is down, the worker takes a verified quiesced snapshot, records the prior target and recovery point, atomically switches `current`, and starts and probes the service. An exact version response is required for success. The installation's `REVISION` and `previous-release` filenames follow metadata in the active release through the same `current` symlink. The worker converts any bootstrap metadata to this layout before stopping the service.

If the candidate fails after a switch, the worker stops it and restores the verified quiesced snapshot. It retains the displaced database and its sidecars in the private job recovery directory. The worker holds a durable application startup guard while restoring the database and switching back to the previous release. It records the prepared recovery before releasing the guard, then restarts the previous release and verifies its exact version. Candidate writes made after it opened the live listener are preserved in the displaced database for recovery. An interrupted cutover reconciles the durable phase and live link/version before serving another deployment. A guard, database or sidecar that the worker cannot look at is not taken for absent; the recovery fails instead. The restore looks at every file before it changes the first one, so a refusal or a failed look changes nothing in that attempt. After an earlier crash it can still find the files split between the live location and the job directory. The live main file gets its second name in the job directory before any sidecar moves, so at every step either the live or the displaced set is complete. A restarted worker finishes an interrupted restore, also when a backup has read the live database in between: an empty `-wal` or `-journal` file and any `-shm` file hold no writes and do not stop it. A displaced file is never overwritten. The restore refuses when a live `-wal` or `-journal` file has content although one with content was already displaced, although the live main file is gone and a displaced one exists, or although the restored database is already in place, when the live and the displaced main file are different files before that, and when a `-wal` or `-journal` with content was displaced without a main file and there is a live one. The log then names `restore-by-hand` as the way to go on.

**No live file is deleted or overwritten.** The live main file, `-wal` and `-journal` can hold data, and another program can write to them after any look. So the worker and `restore-by-hand` never delete or replace a file at these paths. They move it to a free name in the job directory first and look at it there. Only a `-shm`, which holds no data, is deleted in place.

- The worker moves the live main file, and an empty sidecar that the displaced set has no room for, to `taken.partial` in the job directory. If the main file is the displaced one, only this second name is removed. An empty sidecar is kept in `set-aside-<n>`, because a program that has it open can still write to it.
- If something else is there, such as another main file or a sidecar that has content by now, the recovery stops and names it. `taken.partial` stays as it is, also after a restart, until `restore-by-hand` moves it to `set-aside-<n>`.
- The restored database gets the live name as a hard link, which fails if a file has that name. `restore.sqlite3` is removed after that. From the move of the live main file until the link, no database is at the live path; the startup guard is set during this time, and a run that stops here is finished by the next one.
- Sidecars beside a restored database that is already in place are not touched.

**What is not noticed.** A program that writes to the live database during a recovery and closes it cleanly leaves no trace that the worker checks. Before the worker puts the restored database in place, such writes are not in the restored database and the displaced copy may be damaged; the database put in place is still the verified snapshot. After that, such writes stay in the live database, which is then the snapshot plus those writes. Keep every other program that writes away from the database during an update.

If recovery cannot be confirmed, the receipt reports `rollback_failed` and the worker prevents further switches until operator recovery.

The worker restores the database and not the [reconciliation ledger](server-backup.md), which only grows. **Rollback floor:** once the ledger holds a `visible_to_trusted`, `visible_to_revoked` or `visible_to_fenced` entry, a Server from before [hidden rooms](room-visibility.md#migration) refuses to start with it, so a rollback to such a release ends as `rollback_failed`. Creating the first hidden room writes that entry, also while the update is still being judged. Going forward to the new release from there has no supported procedure yet; the [operator guide](server-backup.md#hidden-rooms-need-the-ledger-795) says how to avoid the case and what to leave untouched.

A fixed host-installed `notice_command` invokes `teamup-server` from a release with the maintenance-notice CLI. This command must stay available throughout the update. The worker appends `maintenance-notice --db PATH` and the approved transition. The worker records the announcement attempt before calling the notice helper. It records approval to cut over only when the acknowledged notice has enough lead time remaining. By default, at least 30 seconds must remain after acknowledgment. A shorter lead is configurable for isolated testing, with a six-second minimum. A terminal notice is sent as `completed`, `rolled_back` or `failed` and can be retried independently of service state. When an announcement could have committed without a usable acknowledgment, the worker finishes that same notice ID if present.

## Host configuration

The example [systemd unit](../../deploy/server-update/teamup-server-update.service) uses an independently installed worker. Install the worker's `scripts/ops/server_update/`, `scripts/ops/snapshot_sqlite.py`, and `scripts/ops/restore_backup.py` from a reviewed checkout under a root-owned working directory. Use Python 3.11 or later to run the worker. Configure the target Python interpreter separately. Use an absolute, persistent interpreter path because the candidate virtual environment links to it.

The example [configuration](../../deploy/server-update/example.json) contains host-local values. Set `User` and `Group` in the worker unit to the Server's OS identity and keep the worker configuration and notice helper root-owned. An existing root-owned installation can stay in place while an operator bootstraps a separate service-owned deployment root. Build and install the bootstrapped Server into its final release directory before starting it so its virtual environment entry point uses the correct path. The application service, including its drop-ins, must start `current/.venv/bin/teamup-server`. Install the [recovery guard drop-in](../../deploy/server-update/10-recovery-guard.conf) for the application service and adjust its marker path to `state_dir/recovery.pending`. Verify that all automatic application starts use this condition. Keep the worker's state directory and live database on the same filesystem to support atomic recovery publication.

The configured commands must refer to the same application unit and must wait for the requested action to finish. For a system unit, give the service identity only the exact two systemctl invocations needed for that unit, with `NOPASSWD` and `NOSETENV`. Validate local sudoers configuration with `visudo`. For a user-managed application unit the same OS identity can use exact `systemctl --user` invocations. Set `smoke_args` to the applicable application flags such as `--liveness`. The worker supplies a separate loopback address and disposable database for each smoke check. The application unit retains its production arguments. Protect the fixed command configuration, the installed worker and the notice helper from writes by the application account.

Set `TEAMUP_SERVER_UPDATE_SOCKET` in the application unit to the worker's configured `socket`. Before granting deploy permission, verify that the existing Server can publish maintenance notices, the worker can read the approved feed through the host's network path and the correct Server assets are listed. A local catalog or mirror is useful for offline hosts. Keep any copied catalog and mirror operator-controlled and update them together. Leave the worker enabled independently of application restarts.

### Recover by hand after `rollback_failed`

1. Stop the worker, the application service, and every other program that uses the live database, scheduled backups included. Leave `recovery.pending` in place. Consult the service and worker journals for the cause. Keep the job directory.
2. Look at the state. This changes nothing.

   ```sh
   python3 -m scripts.ops.server_update restore-by-hand --config /absolute/config.json
   ```

   It prints the job, which files hold the candidate's writes, and what would be done.
3. Run the same command with `--apply`. After an interruption or a failure, run it again; it goes on where it stopped.
4. If the snapshot was restored and the application service is configured with `--reconciliation-ledger`, reconcile the live database before the service starts, as the [backup contract](server-backup.md#hidden-rooms-need-the-ledger-795) requires. Neither the worker nor `restore-by-hand` does it. Without a ledger in the configuration, skip this step's command. Run it as the service user, with the deployment's original ledger:

   ```sh
   install_root/current/.venv/bin/teamup-server reconcile-restore --db /absolute/live.db --ledger /absolute/reconciliation.jsonl
   ```

   `install_root` is the value in the worker configuration.

   - **If it refuses,** do not start the Server. The rows in the database are unchanged. Read the message and check that the ledger file exists, is the original one, and is complete. A partly written last line is a known cause ([#820](https://github.com/Jianyu010/TeamUp/issues/820)). If the ledger is past the rollback floor above, the previous release refuses it. Run the command again when the cause is corrected.
   - **Known defects.** A member who was removed and invited again before the snapshot is expelled ([#825](https://github.com/Jianyu010/TeamUp/issues/825)). Check the member lists afterwards and invite such a member again. A removed member may still be recorded as the leader of a room ([#836](https://github.com/Jianyu010/TeamUp/issues/836); not reproduced).

   Then start the application service and check that it reports the previous version.
5. Acknowledge the recovery, then start the worker. The acknowledgment checks that the `current` symlink and the live version match the job's prior release, and it preserves the original receipt. It refuses while a `-wal` or `-journal` file with content is not known to be beside its own main file, also if you restored the database without `restore-by-hand`. It names these files; **Sidecars without their main file** below describes the check.

   ```sh
   python3 -m scripts.ops.server_update acknowledge-recovery --config /absolute/config.json
   ```

Run the commands as the worker's OS user. `restore-by-hand` exits with 0 when it did its work or has nothing left to do, and with 1 when it refuses or fails. It prints the state first, also before most refusals. Its output names files for the operator. It never prints database content, and its log entries name no path.

**What it does.** It holds the worker lock and uses the worker's own operations on the latest job: it arms `recovery.pending`, restores the verified snapshot, points `current` to the previous release, records `recovery_ready`, and removes `recovery.pending`. It does not start or stop a service and does not change the receipt. It restores the database in the cases in which the worker does: `current` points to the candidate, or the job records that the database must be restored. If the job records that the candidate never ran on the database, the database stays as it is.

**A restored database that was used.** The restored database is in place, and it differs from the snapshot or has a `-wal` or `-journal` with content. This is normal when the previous release started and the recovery failed after that. The command keeps the database with the newer writes, does the rest, and says so. To be sure that the live database is the one that this job restored, the worker records the inode number of the file in `restored-file` in the job directory before it puts the file in place. The record counts only if the live file is not the displaced one, no `restore.sqlite3` is left except as a second name of the live file, and one of these holds: a displaced file exists, the job records `recovery_ready`, or the record says `displaced-nothing`. The worker adds that note when no main database file was there to displace. Otherwise the command refuses. To go on when the record does not fit the other files, rename `restored-file` in the job directory and run the command again. It then decides without the record.

**A used database without a matching record.** An older worker wrote no record, or another file took the place of the restored one. The command refuses, because only a person can decide. Copy the live database with its sidecars to a new private directory and look at the copy. A job whose restored database was put in place by a worker without this record, and was used after that, always needs `--keep-live-database`.

- If it is the database to go on with, run the command with `--apply --keep-live-database`. It does not touch the database, does the rest, and says that the database was kept at your request and that no record shows that this job restored it.
- If it is not, and the service is stopped, move the live main file and every sidecar together to a new private directory on the same filesystem, and run the command with `--apply`. It then restores the snapshot. Keep the moved files.

**What the worker refuses and this command does.** Another program may have written to the live database during the recovery. The command sees this when a live `-wal` or `-journal` has content although one with content, or one of the same name, was already displaced, when the live main file is not the displaced one before the restored database is in place, and when only sidecars with content were displaced and there is a live main file. It moves these files to a new directory `set-aside-<n>` in the job directory, as `database.sqlite3` with its sidecars. It copies the sidecars first. The move of the main file then completes the set in one step, so a later writer gets a set of its own, and two sets are never mixed. Until the directory has its final name it is `aside.partial`; the next run finishes it. A live sidecar moves there as `original.sqlite3-wal` or `original.sqlite3-journal` and takes the place of its copy after the two were compared. If a program put a new database at the live path in the meantime, it keeps that name, because it can belong to either.

Live sidecars with content but without a live main file are set aside in the same way, also when no displaced main file exists. Nothing shows whose they are.

Sidecars that were displaced without a main file stay under their displaced name, and no main file is put next to them. A live main file found then goes to `set-aside-<n>`. It can be a new database of another program. It can also be the candidate's, if a worker from before [#844](https://github.com/Jianyu010/TeamUp/issues/844) stopped during its restore, because that worker moved the sidecars first. Nothing in the files shows which.

**Sidecars without their main file.** Every `-wal` or `-journal` file with content that is not known to be beside its own main database file is unresolved, wherever it lies: at the live place, displaced, in `set-aside-<n>`, or in a directory that you made in the job directory. It can hold the last writes of the candidate. Every run of the command names these files with their full paths, also a dry run and a run after the recovery is prepared. It then does not say where the candidate's writes are, because nothing shows it. An ordinary recovery leaves no such file.

A main file of the same name beside it is not enough. It counts as the sidecar's own only if all of these hold:

- It is not empty and begins like an SQLite database. It has the page size that the sidecar states, and for a WAL it is in WAL mode.
- The two are known to have stood together. When the worker or the command moves a set, it first writes the inode numbers of the main file and of each sidecar to a `.set` file: `displaced.set` in the job directory, or `database.set` in `set-aside-<n>`. A pair without such a line, such as one that you put together or one that a worker without this record displaced, is unresolved. At the live place there is no such line. Before the restore the command takes the live files as one set. `acknowledge-recovery` does so only if `restored-file` records the live main file or the job records that the candidate never ran on the database.

Every main file in another place can be the one that they belong to: the displaced one, one that was set aside, any other file in the job directory that ends in `.sqlite3` or begins like an SQLite database, and the live one unless `restored-file` records that this job restored it. The snapshot, the copies made from it and empty files are not. A main file outside the job directory is not found. When the command finds none, it says where it looked and for what.

Do not delete any of these files, and do not open one alone: the main file alone can look complete without the last writes. For each pair the command prints a check to copy into a shell. The check copies the main file twice, once alone and once together with the sidecars, into a new private directory `check.<random>` in the job directory. It needs free space for these copies. It prints whether each copy passes SQLite's integrity check, the tables in which the number of rows differs, and the time of the last message in each copy. A missing or empty copy is reported and never created.

The check cannot prove that the files belong together. Files that do not can also give `ok` and more rows, while other rows are lost. Compare `alone.sqlite3` and `together.sqlite3` yourself: look for rows that you know, and at the times of the last messages in each. Open only copies, and keep all the original files. A damaged copy is a sign that the files do not belong together.

While such files exist, `acknowledge-recovery` prints the same text and refuses. After the check, run it with `--files-checked`. `restore-by-hand` refuses an acknowledged recovery, so it does not name the files after that.

**A program that writes during the restore.** The restore looks at all live and displaced files before it prepares `restore.sqlite3`, so that a refusal costs no copy, and again after that, directly before the first change. If a `-wal` or `-journal` with content appeared or changed in between, or a main file was replaced or removed, it refuses with "live database changed during recovery". Readers such as a scheduled backup do not stop a restore: an empty `-wal` and any `-shm` do not count. After any other change, for example when the last reader closes and SQLite moves the WAL into the main file, it looks again after half a second, up to three times, and refuses only if two looks in a row never agree. The prepared copy comes from the snapshot, so it is checked and not made again. The command does the same around its own preparation. Directly before the live main file is moved away, the live place is checked once more: its main file must be the unchanged one that was found, or none if there was none, and no sidecar with content may be there. The sidecars are checked again before the restored database gets its name. So the restored database does not get a sidecar that was there before it, also not after a stop. What the program wrote stays where it is, or in `taken.partial`, and the next run of the command sets it aside. If its sidecar lies beside the restored database, the command keeps it there, says "Not finished" and what to do with it. Do not start the application service before that, because it can use or delete the sidecar.

A `restore.sqlite3` that is not the verified snapshot is replaced by a new one.

**Free space.** The command prints what it needs in the job directory's filesystem and what is free, and refuses before the first change if that is not enough. No main database file is copied to set it aside. The peak is 16 MB plus the larger of these:

- twice the size of the snapshot, if no usable `restore.sqlite3` exists. The restore tool verifies one copy and publishes another; one of them stays, as the restored database. An unusable `restore.sqlite3` is replaced only after that, so its size counts as free for the next item.
- the size of the live `-wal` and `-journal`, if they must be set aside together with a live main file, plus one snapshot if `restore.sqlite3` had to be made first. Without a live main file they are only moved.

A stopped run can leave an unfinished copy: `restore.partial.sqlite3`, or an `aside.partial` without a main file. The command names it, removes it before it copies anything, and counts its size as free. If the live sidecar has other content by now, or is gone, the copy is kept in `set-aside-<n>` instead.

If a copy fails, the command removes it. A preparation that was killed can leave a `.teamup-*` directory in the job directory; the command names it, and it can be removed when no preparation is running.

**When it refuses.** It changes no database file when:

- the service listens or the worker runs
- the latest job is not `rollback_failed`, is acknowledged, or is damaged
- `current` points to neither the previous release nor the candidate, or the job does not record whether the candidate may have run on the database
- the snapshot does not match its recorded digest
- the state of a file cannot be determined; a failed look is not "absent"
- the live database is a used one without a matching record, or the record does not fit the other files
- there is not enough free space

It also stops when it sees that another program writes to the live files while it works. Stop the program and run the command again.

A restored database counts as unchanged when its pages equal those of the snapshot with the recorded digest. SQLite's change counters and version in the file header may differ, because the restore writes them again.

**Where the candidate's writes are.** They are not in the restored database. Before the restore, the command names the set by this rule: without a displaced main file, the live set (for sidecars without their main file, nothing shows whose they are; see above); with two different main files, the displaced set; with one file under two names, the displaced set when its `-wal` or `-journal` has content, otherwise the live set. After the restore they are in `displaced.sqlite3` in the job directory, with the sidecars of that name. A set in `set-aside-<n>` can share its main file with the displaced set. Copy a set to a new private directory and open only the copy, because SQLite changes the files it opens. Except for the check above, never combine files of two sets.

**What stays open.** Whether the worker's own rollback must replay the ledger is tracked in [#822](https://github.com/Jianyu010/TeamUp/issues/822). The following cases need a program other than the candidate that uses the live database after the candidate was stopped. This includes the time of the worker's own recovery, before an operator could stop anything.

- While the live and the displaced main file are one file, a program that writes to the live database can damage the candidate's set. This lasts from the first step of a restore until the live name has been moved.
- If the candidate had closed the database cleanly, a program that wrote to it before the restored database was in place cannot be told from the candidate. Its writes are in the same set.
- Between the last check of the live place and the link that puts the restored database there is a moment in which a program can still create a sidecar without a main file. The place is checked again directly after the link, and the restore then fails instead of going on. Whether the program wrote before or after the link is not known. A new main file in this moment makes the link fail.
- A program that keeps an old file open can go on writing to it. Those writes are lost, or damage the set that has the file now.
- A file that replaced the restored database can by chance have the recorded inode number, if the restored one was deleted before. The command then keeps it as the restored database.

## Assemble a bundle on the target platform

When the Server declares a `teamup-core` dependency, the wheelhouse must include exactly one core wheel. Its filename and distribution metadata must match the release version, including development suffixes. Package assembly, feed publication and the update worker enforce this before installation. Earlier Server wheels without the dependency remain supported.

The packaging entry point is `python -m scripts.ops.server_update package` from the checkout root. The `artifact.py` module is an importable library and has no command-line entry point. Use the trusted tagged checkout for the requested release. Run the following in a Linux environment with the target CPU and Python, using the same wheel platform baseline as the host. This example uses CPython 3.14 and x86_64. The lockfile export provides the hashes for dependency wheels.

```sh
build_dir="$(mktemp -d)"
version="$(python3 -m scripts.ci.version --local --sha HEAD)"
commit="$(git rev-parse HEAD)"
uv build --wheel --out-dir "$build_dir/server" server
uv build --wheel --out-dir "$build_dir/wheelhouse" client/shared/core
uv export --frozen --no-emit-workspace --no-dev --package teamup-server \
  --format requirements-txt > "$build_dir/requirements.txt"
uvx --python 3.14 --from pip pip download --only-binary=:all: --require-hashes \
  --requirement "$build_dir/requirements.txt" --dest "$build_dir/wheelhouse"
python3 -m scripts.ops.server_update package --version "$version" --commit "$commit" \
  --architecture x86_64 --python 3.14 --server-wheel "$build_dir/server/"*.whl \
  --wheelhouse "$build_dir/wheelhouse" --output-dir "$build_dir/artifacts"
```

Check the asset's digest before recording it in the release feed. Install and start the exact resulting bundle against a disposable database on the host baseline before publishing it.
