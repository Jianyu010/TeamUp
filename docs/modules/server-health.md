# Server health

What the Server reports about itself when its own work is slow or stuck. Providers: the Server component for maintenance passes, Collaboration (`teamup_core`) for write turns. Readers: the operator, through the Server's log, and whatever watches the Server, through the [health check](#health-check). Tracked in [#828](https://github.com/Jianyu010/TeamUp/issues/828).

## Slow maintenance passes

The Server runs one maintenance pass at startup and then repeats it. A pass runs all retention sweeps one after another. The Server logs a warning from `teamup_server.maintenance` when a pass is slow:

- **While it runs:** after 10 seconds, then at 20, 40, 80 seconds and so on, doubling each time.
- **When it ends:** one last line with the total time, and whether the pass `finished` or `failed`. Every pass that took 10 seconds or longer, or that was reported while it ran, gets this line.

```text
Maintenance pass maintain_rooms is still running after 10 s; write turn _purge_expired_private_rooms has been running for 9 s
Maintenance pass maintain_rooms is still running after 20 s; write turn _purge_expired_private_rooms has been running for 19 s
Maintenance pass maintain_rooms finished after 27 s
```

While a pass runs, the line also names the [write turn](#slow-write-turns) that is running at that moment, or says `no write turn is running`. If the turn cannot be read, it says `write turn unknown`, and the reports continue. That turn can belong to a request the pass is waiting for, so it can be older than the pass.

`finished` means only that the pass returned, not that its sweeps succeeded: a pass goes on when one of its sweeps fails. `failed` means that the pass itself ended with an error. Errors of sweeps and of passes are logged separately, with their tracebacks.

Rules:

- The limit of 10 seconds is fixed and has no setting. Shorter passes log none of these lines.
- Times come from a monotonic clock, so a change of the system time does not affect them.
- Times in the lines for a running pass are rounded down, so a line never claims more time than has passed.
- These lines contain only the name of the pass, the name of the write turn and times. They never contain room names, member names, IDs or message text. The name is the name of the function that runs the whole pass, not the sweep that is slow inside it.
- Reporting runs on its own thread, because the maintenance thread is the one that is stuck. It uses no database connection or application lock, and stopping the Server does not wait for it.
- If a stop gives up waiting for a pass, reporting continues until that pass ends or the process exits. A pass cut off by the exit has no last line. A later start never revives the stopped loop: it ends after that pass.
- If the machine is too busy to report on time, the line comes late with the actual time, and doublings that have already passed are skipped.
- A log handler that raises an error loses that line. Maintenance and later reports continue. A log handler that blocks is different: it holds up the reports, and it can also hold up a pass that logs an error, and with it a stop, for up to the 5 seconds that a stop waits for maintenance.

## Slow write turns

The Server's writes to its database take turns: one runs, all others wait. A write turn begins when a write gets its turn and ends when it hands the turn on, after its commit or rollback and after its connection is closed. Waiting for the turn is not part of it.

A turn that took 10 seconds or longer, the time after which the Client gives up on a request, is logged as a warning from `teamup_core.collaboration` when it ends, whether it succeeded or not:

```text
Write turn _purge_expired_private_rooms took 27 s
```

A turn that never ends has no such line. The maintenance report above names it while it runs, except for the work at startup (`_initialize`): maintenance has not started then, so a Server that is stuck there logs nothing. An idle Server starts a pass every 15 seconds and each pass needs a write turn, so a stuck turn is normally reported within about half a minute, even if it belongs to a request.

`Collaboration.write_turn()` is the public interface behind that report. It returns the name of the current turn and the seconds it has been running, or `None` when no turn is running. It never waits, neither for the write turn nor for any other lock, so it answers while the turn is stuck. The answer is a snapshot: the turn may have ended when the caller reads it.

Rules:

- The name is the name of the method of Collaboration that asked for the turn, taken from the code. For room commands sent through the common command route it is `submit_room_command`, whatever the command. For the work at startup it is `_initialize`. If the name cannot be found out, it is `unknown`. A write never fails because of its name.
- The line and the interface contain only that name and a time. They never contain room names, member names, IDs, parameters or message text.
- The limit of 10 seconds is fixed and has no setting. Times come from a monotonic clock.
- The line is written after the turn has been handed on, so logging never holds up another write. A log handler that raises an error loses the line and does not change the result of the write. A log handler that blocks holds up the request that was slow, and a stop that waits for it.
- Only this Server process's own turns are named. When another process holds the database, the waiting write has the turn and is the one named.

## Limits on waiting

One slow write must not collect requests without end. Tracked in [#829](https://github.com/Jianyu010/TeamUp/issues/829).

**The write turn.** Writes get their turn in the order in which they asked for it. A write waits at most 4 seconds, and less if its request has already used up its time (below). If it does not get its turn by then, it is refused with `unavailable` and changes nothing: neither the database nor the reconciliation ledger was touched. Collaboration enforces this for every caller. The sweeps of a maintenance pass are the exception to the limit, not to the order. They wait as long as it takes, because giving up would only log errors, and the report above already names the turn they wait for.

A sign-in or password change that is refused this way does not count as a failed attempt ([account login](account-login-v1.md)). Only a password that was checked and found wrong does.

**Request slots.** The Gateway works on at most 38 requests at once, not counting those that need no slot. A request holds its slot from the time its body has arrived until its response starts, so an event stream holds one only while it opens. Of a body that no route reads in full, because the path or method is unknown or the request is a `GET`, the Gateway keeps only the start.

| Requests | Slots | Of these at most for writes, and at most for reads | Queue, for writes and for reads each |
| --- | --- | --- | --- |
| Signed in | 30 | 22 | 2,000 |
| Sign-in and enrollment | 4 | 4 | 100 |
| All others | 4 | 3 | 100 |

- **Signed in** means that the bearer credential belongs to a member who is not retired or to an account session that is still valid, on any route.
- **Sign-in and enrollment** are `POST /v1/auth/login`, and `POST /v1/members` with an enrollment key or an unknown credential.
- **All others** have no credential, an unknown, expired or displaced one, or an enrollment key, and use any other route.
- Each group has slots of its own. So however many requests with bad credentials arrive, they take no place from signed-in requests, nor from people who sign in.
- The version (`GET /v1/version`) and the Console's own files need no slot and are never refused, except during a stop. They use neither the database nor password checks. The [health check](#health-check) needs no slot either, because it must answer when nothing else does, and one shared probe bounds its work.
- **Too many sign-ins or enrollments at once** can still shut out each other. The surplus gets 503, and a person who signs in with the app then reads "TeamUp could not complete sign-in. Check the Server connection and try again." Trying again after a few seconds is right, and does not count as a failed attempt. The [limits on password checks](account-login-v1.md) apply as before: too many of those give 429 and "Too many sign-in attempts. Try again later."
- Finding out whether a credential is signed in costs a read, so the Gateway does it only when it matters. While its route's group (sign-in and enrollment, or all others) has a free slot, a request takes that without being asked. Once none is free, the Gateway asks Collaboration about the credential, on a thread of its own and for all such requests together, and remembers a positive answer for 30 seconds. A signed-in request therefore never waits behind the other groups. This only chooses the slot. Every request is still authorized as before, so a credential revoked a moment ago gains nothing from it.
- Requests that may need a write turn and requests that only read are counted apart, so some slots always remain for the other kind. A stuck write can therefore turn away writes, never reads.
- `GET` requests only read, except those that record something: reading the current Board (`GET /v1/rooms/{room_id}/board`), the operator's transcript and the operator's log. Every other method counts as a write.
- A request that finds no slot waits in its queue, in order of arrival. What is limited first of all is the wait for a Server that does not get on, not the wait behind others ([#918](https://github.com/Jianyu010/TeamUp/issues/918)). A request is refused, and never reaches a handler, when one of these is true:
  - **Its queue has stood still for 4 seconds:** since its arrival, or since the last request of the same group and kind got a slot, if that was later. Requests of another group or kind do not count, because they do not bring this one closer. The check of its credential counts as waiting. So a stuck Server still refuses within 4 seconds, while a burst is served to the end, also on a slow machine.
  - **It has waited for 9 seconds in all**, although its queue moves. The wait for the write turn counts too. Every released Client gives an ordinary request up after 10 seconds (on Windows, reads after 30 since v0.4.10), so an answer still finds its caller. This is also the limit when only a few requests finish now and then.
  - **There is no room to wait:** the queue is full, or the bodies that wait in its group would exceed 32 MiB. For signed-in requests this only protects the memory: a waiting request costs about 12 KiB and its body, so both full queues cost about 48 MiB and at most 32 MiB of bodies. After a restart every session reconnects at once, and that must fit. The other groups have short queues, because anybody can fill them.
- One signed-in member can fill the queue for all others. The Server does not divide it by member.
- A request whose sender has closed the connection leaves its queue and never starts. A request that has started runs to its end, whether or not its sender is still there.

**The answer** is HTTP 503 `unavailable` with `Retry-After`. What a Client may conclude from it is in [Client-Server v1](client-server-v1.md#a-busy-or-stopping-server-829).

## Stopping

When the Server is told to stop:

1. Requests that wait for a slot or for the write turn are answered with 503 at once, as are requests that still arrive on open connections. This includes requests whose credential is being checked and requests whose body has not fully arrived. The rest of such a body is thrown away for up to 1 second, so that the sender can read the answer before the connection closes. A write whose turn comes in that same moment is still carried out and answered as usual.
2. Maintenance starts no further sweep. A running purge batch, the building of a purge index and the pruning of the room log are interrupted. The interrupted transaction is rolled back, and the next pass after the restart takes the work up again, because each of them starts from what it finds in the database. No other sweep is interrupted, because closing a room, for example, writes to the reconciliation ledger before it commits. Those are short, and the stop waits for them as before.
3. Requests that are being worked on have 5 seconds to finish. After that they are cancelled and answered with 503 without `Retry-After`, because their write may still be applied.

The stop logs one line for all of these requests, without a traceback, and only if there were any:

```text
The stop turned away 194 waiting requests and cancelled 1 running request
```

A write that is stuck inside its turn cannot be interrupted if it belongs to a request. The storage then closes only when the write ends, and the stop waits up to 30 seconds for that, as before.

## Health check

`GET /v1/health` says whether the Server can still do its work. A running process proves little: in [#824](https://github.com/Jianyu010/TeamUp/issues/824) the service manager called the Server active while it answered nobody. Tracked in [#827](https://github.com/Jianyu010/TeamUp/issues/827).

| Answer | Status | Meaning |
| --- | --- | --- |
| `{"status":"ok"}` | 200 | None of the signs below. |
| `{"status":"slow"}` | 200 | One of the signs below, for less than 30 seconds. |
| `{"status":"stuck"}` | 503 | One of the signs below, for 30 seconds or longer. |

The answer needs no sign-in, so it contains that one word and nothing else: no names of operations, rooms or members, no times and no counts. It carries `Cache-Control: no-store`.

**Progress** is only what really worked. A write that was committed is progress. A write turn that ended with an error is not.

| Sign | `slow` | `stuck` |
| --- | --- | --- |
| **A write turn is running** | Through the probe, see below | When this one turn has been running for 30 seconds |
| **Storage error:** the database is full, locked by another process, read-only, damaged or cannot be read or written | At once | When 30 seconds have passed since the first error that is not over yet. This needs no further request. |
| **No room for signed-in requests:** all their [slots](#limits-on-waiting) for reads or for writes are taken | When none of these requests has finished for 1 second | When none has finished for 30 seconds |
| **The probe waits for a worker thread** | After 1 second | After 30 seconds, even if maintenance still commits |
| **The probe has a thread, but no result, or it failed** | After 1 second, or at once if it failed | After 30 seconds, if nothing was committed in that time either |

- **No fault of the Server** are answers such as 401, 403, 404, 409 and 422. They do not count as storage errors.
- **Bad credentials cause no alarm.** Slots that are full of sign-ins or of requests that are not signed in do not count, so a stranger cannot cause one.
- **Recovery** is automatic. Each kind of storage error is remembered by itself, and the next commit ends all of them except a full database. An error that comes while a commit is finishing is not ended by it. A finished request ends the lack of room. The answer can stay `slow` for up to 5 seconds longer, until the next probe.
- **A full database** ends only with a write test (below) that begins to commit after the last such error, whatever other errors came before or after it, because a full database can still commit changes that need no new space.

**The probe** takes a worker thread like any request, reads from the database, then takes a write turn and locks the database for writing. It releases both without writing anything, so a Server without traffic stays `ok` and the check causes no writes to disk.

- There is at most one probe at a time, and all callers share it. A finished probe is used again for 5 seconds, so frequent calls cause no extra load.
- **Time when nobody asked** proves nothing by itself. A wait counts from the start of the probe that waits. Failures count from the first to the last of those in a row, however far apart. So one old failure does not make a probe `stuck` that has only just begun to wait. A commit ends what was counted before it, except for the wait for a worker thread.
- The probe waits for its write turn as long as it takes, like maintenance. Once it has the turn, it waits at most 0.1 seconds for a lock that another process holds, so that it does not keep other writes waiting. Not getting the lock is the storage error "locked", as it is for any write, not a failed probe. A lock that is held for a moment can therefore show `slow` for a few seconds.
- The answer itself needs no worker thread, no database and no slot. It comes within about 1 second, also while the probe is stuck.

**The write test.** After a storage error somebody must write to find out whether it is over. A second maintenance loop does this every 5 seconds, and only while there is an error: it writes 64 KiB into a new table, removes the table and commits. A success means that writes of this size work again. A larger one can still fail, and then the error is back at once. It waits at most 0.1 seconds for a lock that another process holds, so it does not keep other writes waiting: not getting the lock is an answer too. Nothing remains in the data. The first test that succeeds can leave the file up to 100 KiB larger, and later writes use that space. A health request never causes such a write.

**The log** gets one warning from `teamup_server.health` when the answer or its reason changes, noticed when somebody asks. The same line comes at most once a minute. If the answer changed to it more often, the next line says how many times. The answer itself is never held back. The lines contain no names. Which write turn is stuck is in the [maintenance report](#slow-maintenance-passes).

```text
Health is slow: storage error (SQLITE_FULL)
Health is stuck: storage error (SQLITE_FULL)
Health is ok
Health is slow: no slot for signed-in requests (14 times since the last such line)
```

**Not shown:** a maintenance pass that is stuck while it holds no write turn. The answer stays `ok`, because requests are still served. Only the [maintenance report](#slow-maintenance-passes) in the log shows it.

The limits are fixed and have no settings. A Server that is stopping answers 503 `unavailable`, like every other request, also when the health request was already under way.

### Watching a Server

Ask every 30 seconds with a time limit, and alert when two checks in a row fail:

```bash
curl --fail --silent --show-error --max-time 5 http://127.0.0.1:8765/v1/health
```

`curl` ends with an error for `stuck`, for a Server that does not run and for one that does not answer in time. All three need attention. The Server probes only when it is asked, so a check that runs rarely can see `slow` first and `stuck` only the next time. Through [Team HTTPS](team-https.md) the same path also checks the way in from outside.

The check only reports. Do not let it restart the Server: a restart begins unfinished work again, which is what made #824 last. Look at the log first. TeamUp contains no watcher and restarts nothing by itself.

## Interfaces of Collaboration

- `probe_storage()` reads, then takes a write turn and SQLite's write lock, and writes nothing. It returns nothing and raises when any of that fails, except when another process holds the lock: that it only records for `storage_error()`. It can wait as long as another write holds the turn; a stop ends that wait.
- `seconds_since_commit()` returns the seconds since a write was last committed, or `None` if none was. A turn that failed or wrote nothing does not count.
- `storage_error()` returns SQLite's name of the oldest storage error that is not over yet, and the seconds since then, or `None`. The name is `storage_closed` if the storage guard has closed the storage.
- `retry_storage()` runs the write test if there is a storage error and does nothing otherwise. It always returns `False`, so it can be scheduled like a maintenance pass, and logs no error, because the health check reports it.
- `write_turn_by` is a context variable. A caller sets it to the monotonic time by which its writes must have their turn; the usual 4 seconds apply as well. The Gateway sets it for each request. Maintenance ignores it.

`write_turn()`, `seconds_since_commit()` and `storage_error()` never wait.
