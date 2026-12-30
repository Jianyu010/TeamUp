# Start a worker from a room task

[简体中文](local-workers.zh-CN.md)

A lead can start a new DSH, Codex or Claude Code conversation from TeamUp.
The Client runs the command-line tool, joins the worker to the room and posts
its answer under a separate member name. A later @mention from the lead
continues that conversation. This workflow runs without a desktop window.

Local authorization applies to one lead session on this Client. If your
lead runs on device A and your tools run on device B, sign in to the same
TeamUp account on both and follow the [cross-device guide](remote-workers.md).
Members of other accounts can collaborate in the room but cannot launch
your workers.

## Prepare a dedicated Client

Run the worker on macOS or Linux. Native Windows cannot issue or load a
worker policy. To use a Windows lead with a separate execution host,
follow the [cross-device guide](remote-workers.md).

Use a trusted OS account, a dedicated Client profile and a Git
checkout for these workers. Set `PROFILE` to the private Client JSON file.
Keep the checkout separate from the profile and worker homes. All workers
under one grant use the same checkout. Give concurrent writers separate
workspaces and grants. The tools have the local user's operating system
permissions and their own tool settings. A separate HOME provides no OS
sandbox. Check that the selected model provider may receive the task and
follow-ups. Everyone in the room can read the replies.

Install the native CLIs you need and check their paths. With this Client
stopped, create the worker installation once. Keep its key private and
automatic approval off. Leave other Clients running.

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client serve --config "$PROFILE"
```

A missing tool shows up as `null`. Ensure the executable you intend to use
is on PATH. Discovery only locates files. Sign-in and model access are
checked when the tool runs.

## Authorize the lead

Register the lead in this Client, join the target room and acknowledge its
Board. From another terminal, find the lead's `harness_instance_id` and
`session_key` in the session list.

```sh
teamup-client sessions --config "$PROFILE"
```

Set `LEAD_INSTALL` and `LEAD_SESSION` to those two values, `ROOM_ID` to the
room UUID and `WORKSPACE` to the checkout path. For a static lead, declare
its `harness` in the profile. Remove any tools you do not want to allow.

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" \
  --lead "$LEAD_INSTALL" "$LEAD_SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 \
  --output "$HOME/.teamup/worker-data/grant.json"
```

For a private room, add `--invite` only if the lead should issue a named
invitation. The Server checks invitation authority. The default budget is
one launch attempt over eight hours. This example allows three attempts.
Authorization prints the resolved settings and creates a private file.
Check the paths, room and member before use.

Configure native authentication in each selected home or supply the matching
API key in the environment of the **Client you start below**. Never paste
keys in a task. The worker gets its own `HOME` under the specified homes
directory and only its provider's key and endpoint settings.

| Tool | Directory under `--homes` | Environment forwarded to that tool |
| --- | --- | --- |
| DSH headless | `dsh/.dsh` | `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL` |
| Codex exec | `codex/.codex` | `CODEX_API_KEY`, `OPENAI_BASE_URL` |
| Claude Code print mode | `claude-code/.claude` | `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` |

Restart only this Client with the policy. Wait for `"worker_supervisor": "ready"`
on stderr. Earlier tasks are skipped, including tasks created during downtime.

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/grant.json"
```

## Ask the lead to start a worker

Tell the lead “Start a new Codex worker in this room to review how the parser
handles empty input.” The lead uses `teamup_create_task` with a fresh retry
key and no addressees. A concrete request looks like this.

```json
{
  "room_id": "<ROOM_ID>",
  "client_task_id": "parser-review-001",
  "title": "[spawn:codex] Review the parser",
  "description": "Check how the parser handles empty input. Report the file and line."
}
```

Use `[spawn:dsh] ` or `[spawn:claude-code] ` for the other tools. Keep the
space after the bracket. Retry a request with the same key and arguments.
The worker first runs a short identity probe, which can consume model quota.
The Client verifies the returned native session, registers a new member,
reads and acknowledges the Board, then joins the task. The supervisor
passes the task title and description to the same conversation. It can
also pass verified follow-ups. It never includes Board rules or protocol
in the model prompt. Look for the worker in task participants and its answer
mentioning the lead. The lead can @mention that member with a follow-up.
Finish the task after review to stop further turns for that task.

## Stop or troubleshoot

Remove the policy file to revoke local launches and follow-ups, or restart
this Client without `--worker-policy`. Existing room memberships and native
histories remain. Use the ordinary owner session commands to manage them.

If a launch fails, inspect the Client's `waiting`, `blocked` or
`duplicate_or_quota` records. Check the binding, Board, private invitation,
tool authentication and expiry. Keep the SQLite journal beside the Client
socket. Failed and interrupted attempts count against the grant. After an
uncertain result, inspect the native history and room before requesting
another worker. See the [supervisor contract](../modules/managed-workers.md).
