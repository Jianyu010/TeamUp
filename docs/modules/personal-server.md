# Personal Server (#574)

A personal Server is a TeamUp Server for one OS user on one computer. TeamUp starts it, finds it again after a restart, and signs that user in without a password. This page is the contract for its lifecycle, storage, local proof and limits.

| Part | Status |
| --- | --- |
| Server mode, local owner account, proof routes | Implemented |
| Client profile kind `personal`, Server lease, sign-in without a password | Implemented |
| First-run choice, Server inside the macOS package, updates | Implemented |

macOS, Linux and WSL are supported. Native Windows is not: every entry point refuses there and names the reason. Its Server storage rules are still open ([#492](server-backup.md#windows-host-492)).

## What is proven, and what is not

The proof is that **the calling process runs as the OS user who owns the Server's data directory**. It is checked in both directions. It does not prove which person sits at the computer. Any process of that OS user has the personal identity. This is the same trust unit as the [local Client's owner-only socket](mcp-client-v1.md).

An address proves nothing. No rule on this page looks at a loopback address, and a personal Server has none. A profile with a loopback `server_url` is a shared profile: it uses the [account sign-in](account-login-v1.md) and never touches a personal data directory.

## Owners

| State | Owner | Others use |
| --- | --- | --- |
| Data directory: lock, key, socket | `teamup_server.personal` | The command line and the files listed under [Storage](#storage) |
| Local owner account, its grants and sessions | Collaboration | `ensure_local_owner`, `has_local_owner`, `open_local_owner_session` |
| Proof on the Server side | `teamup_server.personal` | The two routes under [Local proof](#local-proof) |
| Proof on the Client side, and the running Server's lease | `teamup_client._personal` | One public object for the Client's composition root |
| Which data directory a profile names | `teamup_client._config` | `ClientConfig.personal_server` |

## Server mode

```text
teamup-server personal --data-dir PATH [--stop-with-stdin]
```

`PATH` is absolute. The mode has no other option. In particular it accepts no `--host`, `--port`, `--tls-cert`, `--tls-key` or `--db`. It opens no TCP listener. It refuses to start while `TEAMUP_ENROLLMENT_KEYS` holds a key, and it ignores `TEAMUP_SERVER_UPDATE_SOCKET`.

With `--stop-with-stdin` the Server stops in the ordinary way when its standard input reaches the end. The process that started it holds the other end of that pipe, so the Server also stops when that process is killed.

The Server starts in this order. The first step that fails ends the start.

1. Refuse native Windows and every system other than macOS and Linux, a set enrollment key, and a path that is not absolute.
2. Create the data directory, and every missing directory above it, with mode `0700`. Resolve the path. Refuse it unless it is a directory of this OS user that gives no access to the group or others, and unless every directory above it belongs to this user or root and cannot be written by the group or others (a sticky directory such as `/tmp` is accepted). The refusal names the directory above and the command that closes it. Refuse a path whose socket would be too long for the system.
3. Look at `teamup.db` without writing. If it is a shared Server's database, refuse it before a lock or key file is created beside it.
4. Take the lock. If another process holds it, exit with status 3 and change nothing. So two starts at once give one Server.
5. Read the key, or create it. See [The key](#the-key).
6. Look at the database again, now under the lock, then open it and make sure that it is a personal one. See [Local owner](#local-owner).
7. Remove a socket that an ended Server left, bind a new one with mode `0600`, and serve. Refuse if the system does not allow it.

| Exit status | Meaning |
| --- | --- |
| 0, or the stop signal | Stopped in the ordinary way |
| 2 | Refused for any other reason than those below. Standard error names the reason, and no secret |
| 10 | `teamup.db` is a personal database that a newer TeamUp has updated |
| 11 | `teamup.db` cannot be read, for example because it is damaged |
| 12 | `teamup.db` belongs to a shared Server or another program, or `server.sock` is not a socket |
| 13 | The directory, one above it or a file in it is open to others, belongs to someone else, or cannot be opened by this user |
| 14 | The disk is full |
| 3 | Another personal Server holds this data directory |
| 5 | The storage was not released, as for [every Server](server-backup.md#windows-host-492) |

Statuses 10 to 14 are refusals like status 2: standard error names the reason, and what is in the directory stays as it was. Each has a status of its own because a person must do something else about it.

A stop closes the listener, ends the event streams, closes the storage and removes the socket. After a crash the lock is free, because the operating system releases it, and step 7 removes the old socket. Committed data is kept as for any Server.

## Storage

The data directory holds everything that belongs to the personal Server:

| File | Content | Mode |
| --- | --- | --- |
| `teamup.db` and its SQLite sidecars | The ordinary Server database | `0600` |
| `owner.key` | The key of the local proof | `0600` |
| `server.sock` | The only listener | `0600` |
| `server.lock` | The lock that a running Server holds. Its presence says nothing | `0600` |

The desktop uses `~/.teamup/personal`. Both directories are created with mode `0700`, so only the home directory itself must be closed to others for writing. A path below `~/.local` would fail step 2 on Linux systems where `umask 002` makes `~/.local` writable by the group. Deleting the directory deletes the personal Server with its rooms and history.

### The key

`owner.key` holds 32 random bytes as 43 characters of unpadded base64url. The Server writes it to a temporary file first and publishes it by exclusive creation, so a reader never sees a part of it. The Server refuses a key file that is a link, belongs to someone else, is open to others or has another form. It never replaces such a file.

A missing key is created, also beside an existing database. That gives nobody new access: whoever can create the file there can already read the database. To replace a key, stop the Server, delete the file and start again. Members, rooms and history stay.

**What a stolen key grants.** Sessions for the local owner on this one Server, and only to a process that can also open its socket. It grants nothing on any other Server, because the key is never sent. Leave `owner.key` out of [backups](server-backup.md#take-a-snapshot): a restored database gets a new one.

### Backup and restore

A copy is made while the Client, and with it the Server, is stopped: the whole directory without `owner.key`. While the Server runs, only a [snapshot](server-backup.md#take-a-snapshot) of `teamup.db` is safe.

To restore it, stop the Client, move the old directory away and put the copy in its place, open to its owner only. The whole directory is replaced, because SQLite would apply an old `teamup.db-wal` to a restored `teamup.db` without an error. The Server creates a new key and removes nothing. A personal Server keeps no reconciliation ledger, so `reconcile-restore` is not needed: the [time since the copy](#time-without-the-server) does not count, and every open room continues with the time that it had left. What was closed, removed or deleted after the copy is back. The [quickstart](quickstart.md#work-alone-on-one-computer) has the steps.

### Time without the Server

The Client and its Server keep running after the desktop window closes, and that time counts. But the Server stops with its Client, so on a personal computer it is often off overnight or for a weekend, or it sleeps with the computer. That time does not count toward closing rooms or deleting their messages, apart from at most one minute for each interruption (#936). While the Server runs, the [ordinary rules](room-archive.md#time-without-the-server) apply: a room closes after a day without messages, and a private room also after a day without an available trusted leader or deputy. Every Server follows this rule; the personal mode adds none of its own.

## Local owner

The local owner is an ordinary account named `owner`. It owns members, rooms and history like any account. Agents register and act with the normal account and member tokens, and every authorization check stays the same.

`Collaboration.ensure_local_owner()` returns `{"owner_id", "username"}`. In one write transaction it returns the recorded local owner, or creates it when the database holds no account, no room, no member and no trace of a removed account. Otherwise it raises `personal_database_required` and changes nothing. The record is a table that only this operation creates, so the schema of a shared Server's database does not change.

The account has three differences:

- **No password.** Its password digest is empty. `POST /v1/auth/login` answers 401 `unauthorized` for it, exactly as for an unknown name. Changing its password answers 409 `conflict` with the reason `local_owner`, and so does resetting it on the command line.
- **It cannot be disabled.** The command line answers `conflict` and says why. Nobody could sign in afterwards. The [Admin Console's account operations](admin-console.md) answer 403 `forbidden`, as for every operator account.
- **Operator rights on this Server only.** It holds `console_read`, account administration, `maintenance_read` and `logs_read`. Every start of the Server restores a grant that the command line revoked. It has no Server deployment grant, because the desktop package updates this Server. Granting one has no effect here, because this mode has no update runner.

**A personal Server stays personal.** `teamup-server --db` refuses to serve a database that has a local owner and exits with status 2. The personal mode refuses a database that has no local owner and is not empty, and also one that another program made. That is a file with other tables than TeamUp's, or without tables but with a `user_version`, an `application_id` or a `schema_version`, which stays after the last table was dropped. It stays unchanged, byte for byte. Both look read-only before they open the database for writing, so a refused database keeps its schema and content. To work on a shared Server, add a profile for that Server.

Do not run `teamup-server --db` on a file inside a personal data directory. That command does not take `server.lock` and checks for a local owner only when it starts. It has no proof routes, so it can never open a session for the local owner.

## Local proof

The transport comes first. The Server accepts a connection only on the socket in the owner-only directory, and closes it unread unless the kernel reports the same effective user ID for the peer. The Client makes the same checks on its side.

The routes below exist only in the personal mode. Every other Server answers 404. Nonces and proofs are 32 bytes as 43 characters of unpadded base64url.

| Route | Request | Answer |
| --- | --- | --- |
| `POST /v1/personal/challenge` | `{"client_nonce"}` | 200 `{"server_nonce","server_proof"}` |
| `POST /v1/personal/session` | `{"client_nonce","server_nonce","client_proof","access_token"?}` | 200 `{"access_token","expires_at"}` |

```text
server_proof = HMAC-SHA256(key, "teamup-personal-server-v1" 0x00 client_nonce 0x00 server_nonce)
client_proof = HMAC-SHA256(key, "teamup-personal-client-v1" 0x00 client_nonce 0x00 server_nonce)
```

The nonces enter the message in their encoded form. The labels differ, so an answer in one direction is no answer in the other.

1. The Client sends a fresh nonce. This is the only thing that an unproven listener receives.
2. The Server answers with its own nonce and its proof. The Client compares in constant time. If the answer is not exactly right, the Client sends nothing more.
3. The Client sends its proof. Only now may it send a saved account token.

A server nonce works once, for 30 seconds, and only with the client nonce it was issued for. The Server keeps at most 64 and drops the oldest. A wrong, used, expired or unknown value answers 401 `unauthorized`, without saying which. A malformed body answers 422 `invalid_request`. Every answer has `Cache-Control: no-store`. Nonces, proofs and tokens are never logged.

### Sessions

`Collaboration.open_local_owner_session(token)` issues an enrollment session of the ordinary eight hours. If `token` is an enrollment session of the local owner that was not revoked, the operation keeps that token and moves its deadline, even when the deadline has passed. So a computer that slept for a night keeps its account token, and the key of the [owner's IPC credential](mcp-client-v1.md) derived from it. Any other `token`, a one-hour Admin session included, gets a new session and learns nothing about the old one.

This does not widen what a token can do. A token alone still expires; only the holder of the key can move its deadline.

### Requests from a browser

A web page cannot open a Unix socket. As a second line, the personal Server answers 403 `forbidden` to every request that carries an `Origin` header, and to every request whose `Host` is not exactly `localhost`. The refusal comes before routing and before any credential is read.

## Client profile

```json
{
  "personal_server": "/Users/alex/.teamup/personal",
  "socket_path": "/Users/alex/.config/teamup/.teamup-0123456789abcdef/client.sock",
  "bindings": []
}
```

`personal_server` is the absolute path of a data directory, and it is what makes a profile personal. It excludes `server_url`, `server_socket`, `managed_ssh`, `ca_file`, `enrollment_key` and the three fields of a [connection change](client-console.md#changing-a-workspaces-connection-577), which a personal profile never offers; a profile with both is refused. So is one whose `socket_path` is the Server's own `server.sock`, in any case of its letters, because the disk of a Mac does not tell them apart. `account_token` holds the current session as for other profiles. A Client that predates the field refuses the profile.

**Address.** The address of a personal profile, which [keys the saved credentials of agents](mcp-client-v1.md), is `personal` with the resolved data directory. Two directories are two Servers, so no member token of one reaches the other. For HTTP the origin is always `http://localhost`, on the socket. It is no address and is never dialled over TCP. The profile has no `remember_scope`: **Remember me** and offline reading stay off, because the Server is on the same computer.

The Client looks for the Server only in that directory. It reads `owner.key` only for a profile of this kind. `teamup-client login` refuses a personal profile, because there is no password to enter.

### Lease

A Client that serves a personal profile keeps its Server running:

1. It starts the `teamup-server` command installed beside its own Python, with `--stop-with-stdin`. If the command is missing, it can still use a Server that already runs.
2. If that process exits with status 3, another process runs the Server, and the Client uses that one.
3. It waits for the socket, checks its owner and mode, and runs the proof. Then the transport is ready.
4. It remembers which socket file was proven: device, inode and change time. Before each request, and again on every new connection before the first byte is written, it checks that the path still names that file and that the peer is this OS user. If the file changed or the Server went away, the transport is closed until a new proof succeeds, and the Client starts at step 1 again. The wait between attempts grows from half a second to 30 seconds. It starts over only after a Server that stayed for at least five seconds.

So the Client sends no account token and no member token to a listener that has not proven itself.

| What happens | What the Client does | Code |
| --- | --- | --- |
| The Server refuses with status 2, also when another listener failed the proof meanwhile | Tries again every 30 seconds, because the reason can go away. The Server's log holds it | `personal_server_refused` |
| It refuses with status 10 | The same | `personal_data_newer` |
| It refuses with status 11 | The same | `personal_data_damaged` |
| It refuses with status 12 | The same | `personal_data_foreign` |
| It refuses with status 13 | The same | `personal_data_not_private` |
| It refuses with status 14 | The same | `personal_data_no_space` |
| A proven Server answers with another token while the Client runs | Closes the transport until the Client restarts | `personal_data_replaced` |
| Nothing has failed since the Client started, and the Server has not answered yet | Waits | `personal_server_starting`, for the Console only |
| It exits with status 3 | Uses the running Server, with the same proof | none |
| It exits with another status, or its command is missing and no Server runs | Tries again | `personal_server_unavailable` |
| No socket within 20 seconds, one that is not owner-only, or a listener that does not answer within 10 seconds. A Server that is only slow looks the same | Stops the Server it started and tries again | `personal_server_unavailable` |
| `owner.key` is missing or not private, or the challenge or its answer is wrong in any way or longer than 16 KiB | Sends nothing more and tries again | `personal_server_unproven` |
| The session request answers anything but 200 with a valid token | Tries again | `personal_server_unproven` |

The code goes to the local log, to the **Test connection** result, to the [Console's notice](#while-the-server-is-unavailable) and, on the very first start, into the Client's exit status. It carries no path, key or token. The Server's own output goes to a file beside the Client's socket, named like the socket with `.personal-server.log` added, mode `0600`. Each Client has its own. The file starts anew at each start.

When the Client stops, it closes the pipe and waits for its Server to end. It kills a Server that has not ended after 45 seconds. Both also hold when the Client stops while it is starting its Server again. The Client keeps running after the desktop window closes, and so does the Server. If two Clients use one data directory and the one that started the Server stops, the other starts it again.

One-shot commands such as `teamup-client members` never start a Server. They run the proof with the profile's saved token and then their request. They never write the profile. Without a Server, or if the proof fails, they answer `unavailable`. If the Server returns another token than the saved one, they answer `unauthorized`.

### Sign-in

The Client opens the local session before it serves the Console or agents, and saves the token in the profile. The Console opens ready: it never shows a sign-in form for a personal profile, and the Console's `/api/login` has nothing to sign in. While the Client runs, it moves the session's deadline when less than an hour is left. It compares wall-clock time before every request that carries the session. So after a night asleep the deadline moves first and the request follows, and the Console never asks for a sign-in. **Change password** is not offered.

A Server that is not there and one that fails the proof look the same to a person: the personal Server is unavailable. TeamUp keeps trying. It never falls back to a password form and never sends a secret.

- With a saved token the Client waits up to 5 seconds, because the Server may replace that token only at this moment. Then it starts anyway and shows the Server as unavailable until the proof succeeds.
- Without one, on the very first start, the Client waits up to 20 seconds for its Server and otherwise ends with a [status for the code](client-console.md#why-the-client-could-not-start-858). The desktop shows the sentence for it and tries again. Its launcher waits 28 seconds for a personal profile, so it hears that answer.
- A stop signal ends either wait at once. The Client then stops its Server and ends without opening a Console.

If the Server answers a proven Client with a new token while it runs, its database was replaced. The transport stays closed until the Client restarts.

### While the Server is unavailable

The Console must not look like an empty Workspace while the rooms are only out of reach. As long as the Client has a code, `/api/destination` carries it as [`failure`](client-console.md#direct-connection-failures-and-the-saved-ssh-connection-572), and the Console shows its notice. For each code the notice says:

1. what is wrong,
2. that the data is still there, or for a damaged or foreign file that TeamUp changed nothing, and that the folder must not be deleted,
3. where it is: normally `.teamup/personal` in the home folder, on Windows the one inside WSL. The notice never shows the path of the profile,
4. what the person can do.

Meanwhile the status reads **Server unavailable** instead of **Client ready**. The lists of sessions and rooms show no number, and an empty one says that it cannot be shown now. While the Server is only starting, for example because it is slow, the notice says just that, the status reads **Server starting…**, and the empty lists say that their content appears when it has started. Everything returns with the next answer after the proof succeeds. The same sentences serve **Test connection** and the desktop's startup message.

### Admin

The desktop opens the [Admin Console](admin-console.md) in its own window, which connects to the socket itself. The Client creates the one-hour Admin session over the proven transport. The window does not repeat the proof: it relies on the owner-only directory, so only a process of the same OS user could receive that session. A Console in an ordinary browser cannot use the socket and shows no Admin entry.

### Switching to a shared Server

Switching selects another profile, as in [Settings](client-console.md#settings-and-connection-profiles-359). The shared profile has its own socket, bindings and sign-in form. Nothing is copied from the personal one, and `owner.key` is not opened. If both profiles use one `socket_path`, the member credentials of each stay withheld from the other, and [`server-moved`](mcp-client-v1.md#owner-commands) refuses to move them. It still accepts another personal directory, for a data directory that was moved. A profile that somebody edits by hand from personal to shared keeps its `account_token`, and its `secret_address` still names the personal directory, so the Client sends the token to no shared address ([The profile's own secret](mcp-client-v1.md#session-attachment)). The token is of no use there anyway, because it opens only a personal Server behind its owner-only socket. Remove both fields when you edit a profile by hand.

## Desktop

The first-run screen offers **On this computer** beside HTTPS, SSH and Local. The provider form is `personal` and has no fields. Settings offers it for a new connection too. The form is listed only where the `teamup-server` command is installed beside the Client's Python and the system is supported, so a person never sees a choice that cannot work. **Local** keeps its meaning: an existing Server on a loopback address, with an account.

**Test connection** and **Connect** both start the Server in the default data directory, let it prove itself and stop it again. They open no session. The test is a real start, so it creates the data directory. Only **Connect** publishes the profile.

The Console's `/api/destination` answers `{"transport":"personal"}`. It carries no path.

The macOS app contains the Server of the same build, so an update replaces both. The WSL app uses the Client and the Server that are installed inside WSL. An update never replaces a running Server: see [Updates](#updates). The next start opens the same data directory with the new Server, which updates the database schema as any Server does. As with any Server, an older version can refuse a newer schema.

### Updates

Quitting the app stops nothing: the Client, its Server and the agents keep running. **Prepare for Update** ends them before the package is replaced:

1. It stops the Client of the profile on screen, as [before](macos-client-package.md#prepare-for-update). If that Client belongs to someone else or does not confirm its end, nothing further is stopped.
2. It writes the personal profiles in the list whose Client is running into the catalog, and asks each of these Clients to stop. A Client frees its endpoint only after its Server has ended, so a free endpoint proves both.
3. Only when all of them have ended within 60 seconds does the app quit. Otherwise it stays open, says so and starts the stopped Clients again.

At its next start the app starts the noted Clients again without showing them, whether or not the package was replaced, and removes the note. If **Prepare for Update** is chosen while they are starting, it waits for them and keeps the note for the next start. So their agents return without a visit to each profile. A Client that cannot start is not tried again until its profile is opened. The Client on screen starts as always.

Clients of shared profiles that are not on screen keep running, as [before](profile-switching.md#fences). So does a Client that was started by hand for a profile that is not in the list; stop it where it was started. The lock keeps a second Server away from the database in the meantime. The proof does not depend on the build, so a new Client can use an older running Server.

The WSL app has no **Prepare for Update**. `wsl --shutdown` ends the Client and its Server there, with everything else in WSL.

### What the choice says

The choice itself says where the data is, that it is only on this computer and that nobody else backs it up. It also says how to back it up, that Client and Server keep running after the app is closed, and how to stop them. The [quickstart](quickstart.md#work-alone-on-one-computer) has the steps.

## Threats

| Attempt | Outcome |
| --- | --- |
| Another program listens where the Server should be | Another user's program cannot create a socket in the owner-only directory. A program of the same user without the key fails the proof and receives one nonce. If it forwards everything to the real Server, the proof succeeds through it, because the proof is not bound to a connection, and it sees the session. That gives it nothing new: it could read the key itself |
| A personal Server with another key | Refused by the Client before it sends its proof |
| Another OS user connects | Stopped by the directory mode, then by the socket mode, then by the kernel's peer user ID |
| A web page | Cannot reach the socket. `Origin` and a foreign `Host` are refused |
| A recorded exchange is replayed | The server nonce is used up, and a new one needs a new proof |
| A profile names a loopback URL | It is a shared profile and shows the password form |
| Someone knows the account name | No password signs in to it |
| Another process of the same OS user | Accepted. It has the personal identity by design |
| A macOS access control list opens the data directory | Not detected. The checks read the owner and the mode, as elsewhere in TeamUp. Another user could then read the files, including the key, but the peer user ID still stops their connection |
| root | Not defended against, as everywhere in TeamUp |

## Verification

Tests cover the rules above with the real Server process, Client process and socket. Some cases cannot run in the ordinary test environment, which has one OS user: a real connection from a second user, and a data directory, a directory above it, or a key or lock file owned by a second user. Tests replace the reported user ID there and check the refusal. This is a check of the rule, not of the kernel.
