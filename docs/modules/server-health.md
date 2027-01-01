# Server health

What the Server reports about itself when its own work is slow or stuck. Providers: the Server component for maintenance passes, Collaboration (`teamup_core`) for write turns. Readers: the operator, through the Server's log, and whatever watches the Server, through the [health check](#health-check). Tracked in [#828](https://github.com/Jianyu010/TeamUp/issues/828) and [#827](https://github.com/Jianyu010/TeamUp/issues/827).

## Slow maintenance passes

The Server runs one maintenance pass at startup and then repeats it. A pass runs all retention sweeps one after another. The Server logs a warning from `teamup_server.maintenance` when a pass is slow:

- **While it runs:** after 10 seconds, then at 20, 40, 80 seconds and so on, doubling each time.
- **When it ends:** one last line with the total time, and whether the pass `finished` or `failed`. Every pass that took 10 seconds or longer, or that was reported while it ran, gets this line.

```text
Maintenance pass maintain_rooms is still running after 10 s; write turn _purge_expired_private_rooms has been running for 9 s
Maintenance pass maintain_rooms is still running after 20 s; write turn _purge_expired_private_rooms has been running for 19 s
Maintenance pass maintain_rooms finished after 27 s
```

While a pass runs, the line also names the [write turn](#slow-write-turns) that is running at that moment, or says `no write turn is running`. That turn can belong to a request the pass is waiting for, so it can be older than the pass.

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

A turn that never ends has no such line. The maintenance report above names it while it runs. An idle Server starts a pass every 15 seconds and each pass needs a write turn, so a stuck turn is normally reported within about half a minute, even if it belongs to a request.

`Collaboration.write_turn()` is the public interface behind that report. It returns the name of the current turn and the seconds it has been running, or `None` when no turn is running. It never waits, neither for the write turn nor for any other lock, so it answers while the turn is stuck. The answer is a snapshot: the turn may have ended when the caller reads it.

Rules:

- The name is the name of the method of Collaboration that asked for the turn, taken from the code. For room commands sent through the common command route it is `submit_room_command`, whatever the command. For the work at startup it is `_initialize`.
- The line and the interface contain only that name and a time. They never contain room names, member names, IDs, parameters or message text.
- The limit of 10 seconds is fixed and has no setting. Times come from a monotonic clock.
- The line is written after the turn has been handed on, so logging never holds up another write. A log handler that raises an error loses the line and does not change the result of the write. A log handler that blocks holds up the request that was slow, and a stop that waits for it.
- Only this Server process's own turns are named. When another process holds the database, the waiting write has the turn and is the one named.

## Health check

`GET /v1/health` says whether the Server can still do its work. A running process proves little: in [#824](https://github.com/Jianyu010/TeamUp/issues/824) the service manager called the Server active while it answered nobody. Tracked in [#827](https://github.com/Jianyu010/TeamUp/issues/827). This contract defines the route, and its code is in the Server. An older Server answers 404 on the path.

| Answer | Status | Meaning |
| --- | --- | --- |
| `{"status":"ok"}` | 200 | None of the signs below. |
| `{"status":"slow"}` | 200 | One of the signs below, for less than 30 seconds. |
| `{"status":"stuck"}` | 503 | One of the signs below, for 30 seconds or longer. |

- The answer needs no sign-in and shows the state and nothing else: no names of operations, rooms, members or paths, no times, no counts and no error text. The reason goes only to the Server's log.
- It carries `Cache-Control: no-store`. The 503 of `stuck` has no error object. Every other status is the ordinary answer of the Gateway: 503 `unavailable` while the Server is stopping, 404 on a Server without the route.
- The answer itself needs no worker thread and no database. It comes within about 1 second, also while the probe is stuck; for a test, that means every answer within 2 seconds. A query string and a body are ignored, as `GET /v1/version` ignores them today, and the answer is the same; another method gets the Gateway's ordinary 405.
- The check only reports. It never restarts the Server, stops a request or changes any state.

**Progress** is only what really worked. A write that was committed is progress. A request whose handler ran on a worker thread and returned is progress, whatever its status; the health check's own probe does not count. A write turn that ended with an error is not progress, and neither is a request that was answered without a worker thread. A 401 for a request without a credential is answered before its handler runs and is not progress.

| Sign | `slow` | `stuck` |
| --- | --- | --- |
| **A write turn is running** | Through the probe, see below | When this one turn has been running for 30 seconds |
| **Storage error:** the database is full, locked by another process, read-only, damaged or cannot be read or written | At once | When 30 seconds have passed since the first error that is not over yet. This needs no further request. |
| **The probe waits for a worker thread** | After 1 second | After 30 seconds in which no request has finished |
| **The probe has a thread, but no result, or it failed** | After 1 second, or at once if it failed | After 30 seconds, if no write was committed in that time either |

- **A busy Server is never `stuck`.** While requests that write keep succeeding, the answer is at most `slow`, with two exceptions. Finished reads alone do not prevent `stuck`, for example on a read-only database, and maintenance can still commit while every request is stuck.
  - A turn that has been running for 30 seconds. Nothing can be committed while it runs, so a Server that still answers reads is called `stuck`.
  - A full database. Small changes that need no new space can still commit, and only the write test ends the error, so the answer becomes `stuck` after 30 seconds all the same: new messages cannot be saved.
- **No fault of the Server** are answers such as 401, 403, 404, 409 and 422. They do not count as storage errors.
- **Strangers cannot cause an alarm.** The check needs no sign-in, and many callers cause no more than one probe. The answer depends only on the Server's own work.
- **Recovery** is automatic. Each kind of storage error is remembered by itself, and the next commit ends all of them except a full database. An error that comes while a commit is finishing is not ended by it. A finished request ends the wait for a worker thread. The answer can stay `slow` for up to 5 seconds longer, until the next probe.
- **A full database** shows only after one of this Server's writes has failed; with no write traffic the probe, which writes nothing, still answers `ok`. It ends only with a write test (below) that begins to commit after the last such error, whatever other errors came before or after it, because a full database can still commit changes that need no new space.

**The probe** takes a worker thread like any request, reads from the database, then takes a write turn and locks the database for writing. It releases both without writing anything, so a Server without traffic stays `ok` and the check causes no writes to disk.

- There is at most one probe at a time, and all callers share it. A finished probe is used again for 5 seconds, so frequent calls cause no extra load. A finished probe's `ok` is used again for 5 seconds as well, so a Server that freezes right after a probe can answer `ok` for up to 5 seconds.
- **Time when nobody asked** proves nothing by itself, and each sign counts its own time.
  - *Storage error:* the 30 seconds count from the first error that is not over yet, whatever later errors of the same or another kind come.
  - *A probe that failed for another reason:* they count from the first to the last failure in a row, so one old failure is not enough.
  - *A probe that waits for a worker thread:* they count from the start of this wait; older failures do not shorten it.
  - A commit ends what was counted before it, except for the wait for a worker thread, which a finished request ends.
  - A caller that has waited 1 second gets the answer that the signs give at that moment. The probe goes on for the next caller.
- The probe waits for its write turn as long as it takes, like maintenance, until the Server is told to stop. Once it has the turn, it waits at most 0.1 seconds for a lock that another process holds, so that it does not keep other writes waiting. Not getting the lock is the storage error "locked", as it is for any write, not a failed probe. A lock that is held for a moment can therefore show `slow` for a few seconds.
- A probe that took 1 second or longer shows `slow` until the next probe has answered.
- A cancelled probe is no result, neither failed nor `ok`.

**The write test.** After a storage error somebody must write to find out whether it is over. A second maintenance loop does this every 5 seconds, and only while there is an error: it writes 64 KiB into a new table, removes the table and commits. A success means that writes of this size work again. A larger one can still fail, and then the error is back at once. It waits at most 0.1 seconds for a lock that another process holds, so it does not keep other writes waiting: not getting the lock is an answer too. Nothing remains in the data. The first test that succeeds can leave the file up to 100 KiB larger, and later writes use that space. The health request itself writes nothing; a storage error that the probe is the first to record starts the write test.

**The log** gets one warning from `teamup_server.health` when the answer or its reason changes, noticed when somebody asks. The same line comes at most once a minute. If the answer changed to it more often, the next line says how many times. The answer itself is never held back. The lines contain no names. Which write turn is stuck is in the [maintenance report](#slow-maintenance-passes).

```text
Health is slow: storage error (SQLITE_FULL)
Health is stuck: storage error (SQLITE_FULL)
Health is ok
Health is slow: no worker thread (14 times since the last such line)
```

**Not shown:** a maintenance pass that is stuck while it holds no write turn. The answer stays `ok`, because requests are still served. Only the [maintenance report](#slow-maintenance-passes) in the log shows it.

**Stopping.** A Server that is stopping answers 503 `unavailable` on this route, also when the health request was already under way. The route reads the Gateway's own stopping flag and holds nothing else.

**Older Clients and Servers.** Clients never call the route, so an older Client is unaffected. An older Server answers 404, which means that this Server has no health check, not that it is stuck; a watcher must tell the two apart. Going back is the same as running an older Server: the route is additive, nothing is stored for it, no setting switches it off, and no existing route changes. The Server probes only when it is asked, so without a watcher the check does no work at all.

**The limits** are fixed and have no settings: 30 seconds from a sign to `stuck`; 1 second before a probe that waits shows `slow`, and the longest a caller waits for a running probe; 5 seconds for which a finished probe is used again; 0.1 seconds for a lock that another process holds, for the probe and for the write test; 5 seconds between two write tests; 60 seconds between two equal log lines; 30 seconds between two checks of a watcher.

### Watching a Server

Ask every 30 seconds with a time limit, and alert when two checks in a row fail:

```bash
curl --fail --silent --show-error --max-time 5 http://127.0.0.1:8765/v1/health
```

`curl` ends with an error for `stuck`, for a Server that does not run and for one that does not answer in time. All three need attention. A 404 means that the Server has no health check: watch `GET /v1/version` instead, and know that it gives no answer when no worker thread is free, which is why the health check is the one to watch. The Server probes only when it is asked, so a check that runs rarely can see `slow` first and `stuck` only the next time. Through [Team HTTPS](team-https.md) the same path also checks the way in from outside.

The check only reports. Do not let it restart the Server: a restart begins unfinished work again, which is what made #824 last. Look at the log first. TeamUp contains no watcher and restarts nothing by itself.

### Simple use cases

Each line says what must be seen. The tests come from these.

| Situation | What must be seen |
| --- | --- |
| A healthy Server | 200 `ok` in well under a second; no write to the database |
| Ten callers at once on a healthy Server | ten times 200 `ok`; exactly one probe started |
| A caller without any credential | the same answer as for any other caller; never 401 |
| Another process holds the database's write lock | 200 `slow` at once; 503 `stuck` once the first probe under the lock is 30 seconds old; 200 `ok` within 10 seconds after the lock is released |
| One write holds the write turn for 40 seconds | 200 `slow` while it has run for less than 30 seconds; 503 `stuck` after that; every answer within about 1 second; 200 `ok` after the turn has ended |
| Forty stuck writers take every request thread | 200 `slow` after 1 second; 503 `stuck` after 30 seconds; every answer within about 1 second; `GET /v1/version` gets no answer |
| A busy Server that still makes progress: forty requests in flight, each finishing within a few seconds, writes keep being committed | 200 `ok` or 200 `slow`, never `stuck`, for as long as requests keep finishing |
| The database is full, and one of this Server's writes has failed | 200 `slow` at once; the write test every 5 seconds; 200 `ok` after a write test has committed |
| The database is full, and no write of this Server has failed yet | 200 `ok`: nothing has recorded the error |
| The database is full, and small changes that need no new space still commit | 503 `stuck` after 30 seconds, although those commits succeed: the storage error is not over |
| A Server that is stopping | 503 `unavailable`; a probe that waits for the write turn gives up without taking it, and the stop does not wait for it |
| An older Server, or any unknown path | 404 |
| The reason for `slow` or `stuck` | only in the Server's log; at most one line a minute; no names in it |
| A Server that stays `stuck` for an hour | nothing restarts and nothing changes; the answer stays 503 `stuck` |

## Interfaces of Collaboration and the Gateway

- `Collaboration.probe_storage()` reads, then takes a write turn and SQLite's write lock, and writes nothing. It returns nothing and raises when any of that fails, except when another process holds the lock: that it only records for `storage_error()`. It can wait as long as another write holds the turn. That wait ends when the Server is told to stop, that is when `Collaboration.close()` has begun and the storage is `closing`; the probe then gives up without taking its turn, so a probe that waits never makes a stop of the Server take longer.
- `Collaboration.seconds_since_commit()` returns the seconds since a write was last committed, or `None` if none was. A turn that failed or wrote nothing does not count. A turn that committed its bookkeeping row has written to the disk, so it counts.
- `Collaboration.storage_error()` returns SQLite's name of the oldest storage error that is not over yet, and the seconds since then, or `None`. The name is `storage_closed` if the storage guard has closed the storage.
- `Collaboration.retry_storage()` runs the write test if there is a storage error and does nothing otherwise. It always returns `False`, so it can be scheduled like a maintenance pass, and logs no error, because the health check reports it.
- The Gateway keeps the monotonic time of the last request whose handler returned from a worker thread, whatever its status; the health check's own probe does not count. The health check reads it to decide whether a probe that waits for a worker thread is `stuck`.

`write_turn()`, `seconds_since_commit()`, `storage_error()` and that time never wait.

## Planned, not implemented

- Limits on waiting requests, and a shorter stop ([#829](https://github.com/Jianyu010/TeamUp/issues/829)).
