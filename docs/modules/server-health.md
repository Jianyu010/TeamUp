# Server health

What the Server reports about itself when its own work is slow or stuck. Provider: the Server component. Reader: the operator, through the Server's log. Tracked in [#828](https://github.com/Jianyu010/TeamUp/issues/828).

## Slow maintenance passes

The Server runs one maintenance pass at startup and then repeats it. A pass runs all retention sweeps one after another. The Server logs a warning from `teamup_server.maintenance` when a pass is slow:

- **While it runs:** after 10 seconds, then at 20, 40, 80 seconds and so on, doubling each time.
- **When it ends:** one last line with the total time, and whether the pass `finished` or `failed`. Every pass that took 10 seconds or longer, or that was reported while it ran, gets this line.

```text
Maintenance pass maintain_rooms is still running after 10 s
Maintenance pass maintain_rooms is still running after 20 s
Maintenance pass maintain_rooms finished after 27 s
```

`finished` means only that the pass returned, not that its sweeps succeeded: a pass goes on when one of its sweeps fails. `failed` means that the pass itself ended with an error. Errors of sweeps and of passes are logged separately, with their tracebacks.

Rules:

- The limit of 10 seconds is fixed and has no setting. Shorter passes log none of these lines.
- Times come from a monotonic clock, so a change of the system time does not affect them.
- These lines contain only the name of the pass and a time. They never contain room names, member names, IDs or message text. The name is the name of the function that runs the whole pass, not the sweep that is slow inside it.
- Reporting runs on its own thread, because the maintenance thread is the one that is stuck. It uses no database connection or application lock, and stopping the Server does not wait for it.
- If a stop gives up waiting for a pass, reporting continues until that pass ends or the process exits. A pass cut off by the exit has no last line.
- If the machine is too busy to report on time, the line comes late with the actual time, and doublings that have already passed are skipped.
- A log handler that raises an error loses that line. Maintenance and later reports continue. A log handler that blocks is different: it holds up the reports, and it can also hold up a pass that logs an error, and with it a stop, for up to the 5 seconds that a stop waits for maintenance.

## Planned, not implemented

- Warnings for write transactions that hold the database for a long time ([#828](https://github.com/Jianyu010/TeamUp/issues/828)).
- Limits on waiting requests, and a shorter stop ([#829](https://github.com/Jianyu010/TeamUp/issues/829)).
- A health check route ([#827](https://github.com/Jianyu010/TeamUp/issues/827)).
