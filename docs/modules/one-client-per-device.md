# One Client on a device, one active connection (#991, part B)

**Status:** contract for [#991](https://github.com/Jianyu010/TeamUp/issues/991), part B. **Not built yet. This page says how it will work, not how TeamUp works today.**
Today every saved connection has its own Client, and they run side by side. Today's behavior is described in [Switching connection profiles](profile-switching.md), and rules 3 and 7 of [TeamUp's basic structure](../architecture/basic-structure.md#what-is-not-enforced-yet) say what isn't enforced. Once this contract is built, it wins where it disagrees with the page about switching, and that page has to be updated then.

## The rule

A physical device runs one Client. Only one saved connection is active, and only its Client runs. A Client that starts on a device where another Client runs refuses, names the other one and says how to switch.

**How it is kept.** One Client process for each saved connection, as today, plus a lock for the device that belongs to no profile. Switching in the window stops the Client of the connection that was shown and starts the Client of the other one. Nothing is moved or deleted, and the change can be undone by removing the lock and the stop on switch.

## The lock

- **Where.** A lock file of the device, not of a profile: in the user's TeamUp configuration folder on macOS and Linux, and in `%LOCALAPPDATA%\TeamUp` on native Windows. Two profiles of one device take the same lock, and so does a profile in another folder. The folder comes from the system's user entry, the password database on macOS and Linux and the user profile folder from the system on Windows, never from `HOME` or another environment variable: a process with another `HOME` takes the same lock.
- **How it is taken.** The running Client holds an operating-system lock on that file for its whole life: `flock` on macOS and Linux, a byte-range lock on Windows, as `lock_endpoint` does for an endpoint today. On Windows a locked byte range can't be read by another process, so the holder's name is written in a header line that is never locked, and the lock is on a byte after it. The file is readable by its owner only.
- **A crashed Client leaves nothing locked.** The system drops the lock when the process ends. The file may stay; a file that is not locked locks nothing.
- **How a second Client recognizes the first.** It tries to take the lock without waiting. If it fails, it reads what the holder wrote into the lock file: the name of the connection, its profile path and the Server address.
- **What it says.** `Another TeamUp Client is running on this device: connection “Work” (https://teamup.example.com). One Client runs on a device. To use this connection, switch to it in the TeamUp window; that stops the other Client. Nothing was lost.` The second Client then ends with a status of its own. It writes nothing and starts nothing.
- **Who may hold it.** Another user of the same computer has a Client of their own. WSL2 and Windows of the same person count as one device, because the rule speaks of the physical machine. The repository owner decided this on 2026-12-31 ([record](https://github.com/Jianyu010/TeamUp/issues/991#issuecomment-8247343598)).
  - **What could not be checked.** There was no Windows or WSL2 to try it on. Two ways are possible, and both need a proof on a real machine: one lock file in a Windows folder that WSL2 also mounts, if a `flock` taken through WSL2 on such a file conflicts with the byte-range lock the native Windows Client takes; or the native Windows Client answering on a loopback port of the Windows host that WSL2 can reach. If neither holds on a real machine, the rule cannot be kept across WSL2 and Windows, and this page says so instead.
- **A Client from before this change** does not hold the device lock and does not know the request to stop. A newer Client cannot see it, so the two can run side by side until the older one is stopped. The window finds it through the endpoint lock of the profiles in its catalog: if that lock is held, a Client runs there. The window tells the person which connection runs and how to stop it, and does not stop it itself.

**At the update, one rule for all.** The connection selected in the window wins. The window asks every Client that holds the device lock to stop, after the same warning as for a switch, with the number of chats and running workers that will go offline; the selected connection starts when the lock is free. The window then tells the person which chats are offline and how to get them back, by switching to that connection.

**After a switch, an agent's connection can't bring the old Client back.** The adapter only talks to a running Client over its socket, and the Client offers no operation that starts one. A Client started by hand is a new Client: it takes the lock like any other, and the window then asks it to stop like any other.

## Switching

- **What the window does.** As in [Switching connection profiles](profile-switching.md), with one change: before the window moves, the Client of the connection that was shown is asked to stop, and the Client of the other connection is started once the device lock is free. The views, the page origins and the fences of that page stay as they are, and no step changes the files of the connection that is left. The order is: check what can be checked without the lock (the profile, the launcher, the socket path); ask the shown Client to stop and wait for the lock; start the other Client; only then move the window. If the other Client cannot be started or reached, the shown Client is started again and the window stays where it was; the person sees the reason of the other connection and that the previous one runs again. If the previous Client cannot be started again either, the window shows a page that names both reasons and says that nothing was lost and how to start a Client by hand.
- **The warning.** The window warns before every switch, not only the first: it names how many chats of the current connection will go offline, and it can be cancelled. Their rooms see those members as offline, exactly as when a Client is stopped today. The repository owner decided this on 2026-12-31 ([record](https://github.com/Jianyu010/TeamUp/issues/991#issuecomment-8247343598)).
- **Nothing is cut off halfway.** The Client that is asked to stop
  1. stops accepting new requests at once;
  2. finishes what it has already accepted: a tool call from a session or a worker, a message it has passed to the Server and is waiting for, and a delivery it has started;
  3. closes its endpoint and gives the device lock back.

  The switch waits for the lock at most 15 seconds. The Client polls for the stop request every half second, and its IPC layer allows 5 seconds for each read or write step, so 15 seconds leaves room for one accepted request to end. If the lock is still held after that, the switch fails with a message that names the other Client and says that a request is still running. Nothing is killed. The switch then withdraws its request, and the Client that was asked to stop accepts requests again; the device is as it was. If that Client does not answer the withdrawal, the message says that no Client on this device accepts requests and how to stop it by hand.
- **Coming back.** Switching back starts the Client of that connection again, with the same profile, sign-in, bindings and agent sessions.
- **What the rooms see.** The members of the stopped connection are offline until the person switches back, as when a Client is stopped today. What the Server does with a mention for an offline member stays as it is. The background workers of the connection that is left end with its Client, after their accepted requests are finished, and a personal Server that belongs to that connection ends with it, as when its Client stops today. The warning names the number of chats and the number of running workers that will go offline.

## People who have several Clients today

Nothing is moved or deleted at the update.

- Members are on the Server.
- Sign-ins are in the profiles.
- Approvals and bindings are in each Client's own database, next to its endpoint.

The first Client that starts after the update holds the device lock. A second one refuses, names the first and says how to switch. The native Windows shell shows one Client and offers to switch, instead of several at once.

## Tests and trial builds

A test or a trial build that needs a second Client names its own device on the command line:

```
teamup-client serve --config <profile> --device <name>
```

- **When it works.** Only if the profile lies in a temporary folder of the system and the Server is on the same computer: a loopback address, or a personal Server. In every other case the Client refuses and says why. A profile that reaches its Server through an SSH connection is refused, because a tunnel can end anywhere. What remains a limit: a loopback address can be forwarded by a proxy on this computer to a Server somewhere else, and the Client can't tell.
- **Why so strict.** An agent can type `--device` as well, and second Clients came about that way before.
- **What the name does.** Clients with different names do not see each other. The name is written into the lock file and into the Client's log line, so a test Client is recognizable.
- **The packaged app never passes it.**
- **Tests of ours that need more.** Two, by reading: the packaged macOS test NS-31, whose profile lies in the real home directory, and the packaged macOS test in `tests/system/test_macos_client_package.py`, which reaches its Server through an SSH fixture. Each needs a temporary home or a stated exception; this page has no exception for them yet.

## The guard

- **One test for each of the seven rules, against a real Server.**
  1. A team has one Server: a profile names exactly one Server, and a personal Server holds one account.
  2. A person has one account there: a username exists once, and a second name is refused while the first is in use.
  3. A physical device has one Client: a second Client on the same device is refused and names the first.
  4. A session has one member: a session gets no second member, and a member gets no second session.
  5. A session of the same account can take a member over: the same account can, another account gets `not_found`.
  6. An account can be used on several devices: one account signs in on two Clients with different device names, and both work.
  7. Only one connection is active: after a switch exactly one Client runs, and it is the one of the shown connection.
- **Every night:** the same start test with the packaged apps: a second packaged Client on one device is refused and names the first.
- **For the text:** a small check that the [rules page](../architecture/basic-structure.md), both README editions and the agent instructions exist and agree on the numbers. The rules page also gets a line in the review checklist.
- **What a check can't recognize.** A team behind two Servers, and a person behind two accounts: nothing in the code links them. A physical device: a test runs as one user on one machine, so it cannot tell two users of one computer from two computers, or WSL2 next to Windows. Chats in DSH Desktop that share one identity because the [current TeamUp plugin](dsh-chat-identity.md) isn't set up (rule 4). A second Client that somebody starts on purpose with `--device`; the strict rule keeps that to temporary profiles and a Server on the same computer. The meaning of new text: the check compares numbers and files, not what a sentence says.

## Simple use cases

| Situation | What must be seen |
| --- | --- |
| A second Client starts while another one runs on the device | it refuses, names the first connection and its Server, says how to switch, and writes nothing |
| The running Client crashes | the lock is free; the next Client starts; the lock file that is left locks nothing |
| A person switches in the window | the shown Client finishes what it accepted and gives the lock back, then the other Client starts |
| A message or a worker's answer is under way when the switch is asked | it is finished; the switch waits at most 15 seconds |
| The other Client still holds the lock after 15 seconds | the switch fails, names the other Client and says that a request is still running; nothing is killed |
| A person has two Clients today | nothing is moved or deleted; the second refuses until the first has stopped |
| The native Windows shell | it shows one Client and offers to switch |
| A test starts a second Client with `--device`, a profile in a temporary folder and a loopback Server | it runs; the two Clients do not see each other; the name is in the log line |
| `--device` with a profile outside a temporary folder, or with a Server on another computer | the Client refuses and says why |
| The packaged app | it never passes `--device` |
| An older Client runs, started by hand | a newer Client does not see it; the two run side by side until the older one is stopped |
| Another user of the same computer starts a Client; WSL2 next to Windows | it runs: the other user has a Client of their own; WSL2 next to Windows count as one device, which still needs a proof on a real machine |
| The warning before a switch | the window warns every time, names how many chats go offline, and the switch can be cancelled |
| The switch fails after 15 seconds | the request is withdrawn; the Client that was asked to stop accepts requests again; the device is as it was |
| The other Client cannot be started after the shown one has stopped | the shown Client is started again and the window stays; the person sees the reason and that the previous connection runs again |
| The previous Client cannot be started again either | a page names both reasons, says that nothing was lost and how to start a Client by hand |
| A process with another `HOME` starts a Client | it takes the same device lock; there is no second Client |
| On Windows a second Client reads the lock file | it reads the holder's name from the header line that is never locked |
| `--device` with a profile that reaches its Server through SSH | the Client refuses and says why |
| At the update two Clients are already running | the connection selected in the window wins; every Client that holds the lock is asked to stop after the same warning as for a switch; the window says which chats are offline and how to get them back |
| At the update a Client was started by a person or by an agent's connection | the same rule: the window asks it to stop after the warning, and the selected connection starts when the lock is free |
| An older Client runs at the update | it holds no device lock; the window finds it through the endpoint lock of its profile and tells the person which connection runs and how to stop it |
| An agent's connection after a switch | it can't start a Client: the adapter only talks to a running Client over its socket; a Client started by hand is a new Client that takes the lock like any other |
| Background workers are running, or a personal Server belongs to the connection | at a switch the workers end with the Client after their accepted requests, the personal Server ends with it, and the warning names both numbers |
