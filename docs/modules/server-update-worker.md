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

If the candidate fails after a switch, the worker stops it and restores the verified quiesced snapshot. It retains the displaced database and its sidecars in the private job recovery directory. The worker holds a durable application startup guard while restoring the database and switching back to the previous release. It records the prepared recovery before releasing the guard, then restarts the previous release and verifies its exact version. Candidate writes made after it opened the live listener are preserved in the displaced database for recovery. An interrupted cutover reconciles the durable phase and live link/version before serving another deployment. A guard, database or sidecar that the worker cannot look at is not taken for absent; the recovery fails instead. The restore looks at every file before it changes the first one, so a refusal or a failed look changes nothing in that attempt. After an earlier crash it can still find the files split between the live location and the job directory. The live main file gets its second name in the job directory before any sidecar moves, so at every step either the live or the displaced set is complete. A restarted worker finishes an interrupted restore, also when a backup has read the live database in between: an empty `-wal` or `-journal` file and any `-shm` file hold no writes and are removed. A displaced file is never overwritten. The restore refuses when a live `-wal` or `-journal` file has content although one was already displaced, or although the restored database is already in place, and when the live and the displaced main file are different files before that.

**What is not noticed.** A program that writes to the live database during a recovery and closes it cleanly leaves no trace that the worker checks. Before the worker puts the restored database in place, such writes are not in the restored database and the displaced copy may be damaged; the database put in place is still the verified snapshot. After that, such writes stay in the live database, which is then the snapshot plus those writes. Keep every other program that writes away from the database during an update.

If recovery cannot be confirmed, the receipt reports `rollback_failed` and the worker prevents further switches until operator recovery.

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
4. Start the application service and check that it reports the previous version.
5. Acknowledge the recovery, then start the worker. The acknowledgment checks that the `current` symlink and the live version match the job's prior release, and it preserves the original receipt.

   ```sh
   python3 -m scripts.ops.server_update acknowledge-recovery --config /absolute/config.json
   ```

Run the commands as the worker's OS user. `restore-by-hand` exits with 0 when it did its work or has nothing left to do, and with 1 when it refuses or fails. Its output names files for the operator. It never prints database content, and its log entries name no path.

**What it does.** It holds the worker lock and uses the worker's own operations on the latest job: it arms `recovery.pending`, restores the verified snapshot, points `current` to the previous release, records `recovery_ready`, and removes `recovery.pending`. It does not start or stop a service and does not change the receipt. It restores the database in the cases in which the worker does: `current` points to the candidate, or the job records that the database must be restored. If the job records that the candidate never ran on the database, the database stays as it is.

**What the worker refuses and this command does.** When another program wrote to the live database during the recovery, the live files are set aside first, together, as `set-aside-<n>.sqlite3` with their sidecars in the job directory. `<n>` is a number that no file uses yet. The candidate's set stays separate in `displaced.sqlite3`. This applies when a live `-wal` or `-journal` has content although a `-wal` or `-journal` was already displaced, and when the live main file is not the displaced one before the restored database is in place. No file with content is overwritten. Only an empty `-wal` or `-journal`, a `-shm`, and a second name of a file that keeps another name are removed.

**When it refuses.** It changes no database file when:

- the service listens or the worker runs
- the latest job is not `rollback_failed`, or its recovery is acknowledged
- `current` points to neither the previous release nor the candidate, or the job does not record whether the candidate may have run on the database
- the snapshot does not match its recorded digest
- the state of a file cannot be determined; a failed look is not "absent"
- **the restored database was used after the restore.** It then differs from the snapshot, or has a sidecar with content. The command never restores over these newer writes. To keep them, point `current` to the previous release if it does not already, remove `recovery.pending` if it names this job, and continue with step 4. To give them up, first copy the live set to a private directory, and get help with the restore.

A restore is recognised as finished when the restored database is in place and its pages equal those of the snapshot with the recorded digest. SQLite's change counters and version in the file header may differ, because the restore writes them again.

**Where the candidate's writes are.** They are not in the restored database. Before the restore, the command names the set by this rule: without a displaced main file, the live set; with two different main files, the displaced set; with one file under two names, the displaced set when its `-wal` or `-journal` has content, otherwise the live set. After the restore they are in `displaced.sqlite3` in the job directory, with the sidecars of that name. If the candidate had closed the database cleanly, a program that wrote to it before the restored database was in place cannot be told from the candidate, and its writes are in the same set. A set that another program wrote to can share its main file with the displaced set. Copy a set to a new private directory and open only the copy. Never combine files of two sets.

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
