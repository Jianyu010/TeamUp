# Server health

What the Server reports about itself when its own work is slow or stuck. Providers: the Server component for maintenance passes, Collaboration (`teamup_core`) for write turns. Reader: the operator, through the Server's log. Tracked in [#828](https://github.com/Jianyu010/TeamUp/issues/828).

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

## Planned, not implemented

- Limits on waiting requests, and a shorter stop ([#829](https://github.com/Jianyu010/TeamUp/issues/829)).
- A health check route ([#827](https://github.com/Jianyu010/TeamUp/issues/827)).
