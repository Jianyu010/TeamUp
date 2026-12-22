"""Disposable Codex CLI with a controlled queue and externally observed turns."""

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

directory, mode, *args = sys.argv[1:]
root = Path(directory)


class SubmissionNotQueued(Exception):
    pass


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    # Wait on the first byte without polling or delaying unrelated logs.
    acquire = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    acquire.argtypes = [
        wintypes.HANDLE,
        *([wintypes.DWORD] * 4),
        ctypes.POINTER(Overlapped),
    ]
    acquire.restype = wintypes.BOOL
    LOCKFILE_EXCLUSIVE_LOCK = 2
else:
    import fcntl


@contextmanager
def writer_lock(path):
    # Lock a separate file so readers can still follow the complete JSON lines.
    # Closing its handle releases the lock even when a fixture process exits.
    with path.with_suffix(".lock").open("a+b") as lock:
        if sys.platform == "win32":
            handle = msvcrt.get_osfhandle(lock.fileno())
            if not acquire(
                handle, LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(Overlapped())
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def append_record(name, row):
    path = root / name
    data = (json.dumps(row) + "\n").encode("utf-8")
    # On Windows, opening in append mode alone can race another process's seek.
    with writer_lock(path), path.open("ab") as output:
        output.write(data)


def record(operation, **values):
    append_record("harness.jsonl", {"operation": operation, **values})


def state(entry):
    path = root / f"turn-{entry['id']}"
    return path.read_text() if path.exists() else "queued"


def input_path(entry):
    return root / f"input-{entry['id']}.json"


def record_submission(operation, thread, entry, **extra):
    record(
        operation,
        text=entry["input"][0]["text"],
        thread=thread,
        submission_id=entry["id"],
        client_id=entry["clientUserMessageId"],
        **extra,
    )


def thread_submissions(thread):
    path = root / "submissions.jsonl"
    if not path.exists():
        return []
    rows = (json.loads(line) for line in path.read_text().split("\n")[:-1])
    entries = [row["entry"] for row in rows if row["thread"] == thread]
    for entry in entries:
        path = input_path(entry)
        if path.exists():
            entry["input"] = json.loads(path.read_text())
    return entries


def update(thread, submission_id, new_input):
    entry = next(
        (
            row
            for row in thread_submissions(thread)
            if row["id"] == submission_id and state(row) == "queued"
        ),
        None,
    )
    if entry is None:
        raise SubmissionNotQueued
    injection = root / "next-update"
    outcome = injection.read_text() if injection.exists() else None
    injection.unlink(missing_ok=True)
    turn = root / f"turn-{entry['id']}"
    if outcome == "steer-before-update":
        turn.write_text("inProgress")
        raise SubmissionNotQueued

    path = input_path(entry)
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(new_input))
    staging.replace(path)
    entry["input"] = new_input
    record_submission("queue_update", thread, entry)
    if outcome == "update-reply-lost":
        turn.write_text("inProgress")
        # The next observer can see the edited input, but this request gets no receipt.
        raise EOFError
    return {"queuedSubmission": entry}


def rpc(method, params):
    if method == "initialize":
        assert params["capabilities"]["experimentalApi"]
        return {"userAgent": "fixture", "platformFamily": "unix", "platformOs": "linux"}
    if method == "thread/queue/add":
        entry = {
            # The bundled CLI allocates a receipt even for a repeated client ID.
            "id": str(uuid4()),
            "clientUserMessageId": params["clientUserMessageId"],
            "input": params["input"],
        }
        append_record(
            "submissions.jsonl", {"thread": params["threadId"], "entry": entry}
        )
        record_submission("wake", params["threadId"], entry)
        return {"queuedSubmission": entry}
    if method == "thread/queue/update":
        return update(params["threadId"], params["queuedSubmissionId"], params["input"])
    if method == "thread/queue/list":
        queued = [
            entry
            for entry in thread_submissions(params["threadId"])
            if state(entry) == "queued"
        ]
        if queued:
            record("queue_list", submission_ids=[entry["id"] for entry in queued])
        return {"data": queued, "nextCursor": None}
    if method == "thread/turns/list":
        thread = params["threadId"]
        entries = thread_submissions(thread)
        turns = [
            {
                "id": "unrelated",
                "status": "inProgress"
                if mode in {"batching", "load"} and not entries
                else "completed",
                "items": [
                    {
                        "type": "userMessage",
                        "id": "human-item",
                        "clientId": "unrelated",
                        "content": [],
                    },
                ],
            },
        ]
        for entry in entries:
            status = state(entry)
            if status in {"queued", "deleted"}:
                continue
            if params.get("itemsView") == "full" and (
                mode != "load" or status == "inProgress"
            ):
                record_submission("observed", thread, entry, state=status)
            turns.insert(
                0,
                {
                    "id": "turn-" + entry["id"],
                    "status": status,
                    "items": [
                        {
                            "type": "userMessage",
                            "id": "wake-item",
                            "clientId": entry["clientUserMessageId"],
                            "content": entry["input"],
                        },
                    ],
                },
            )
        return {"data": turns, "nextCursor": None}
    if method == "thread/queue/delete":
        for entry in thread_submissions(params["threadId"]):
            if entry["id"] == params["queuedSubmissionId"] and state(entry) == "queued":
                (root / f"turn-{entry['id']}").write_text("deleted")
                return {"deleted": True}
        return {"deleted": False}
    if method == "thread/read":
        return {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}
    raise KeyError(method)


if args[0] == "queue":
    if "--help" in args:
        print("--thread --message --resume")
    else:
        prompt = args[args.index("--message") + 1]
        record(
            "notice" if "DO NOT RECONNECT" in prompt else "wake",
            text=prompt,
            thread=args[args.index("--thread") + 1],
            resume="--resume" in args,
        )
elif args[0] == "app-server":
    sys.stdin.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"id": request["id"]}
        method = request["method"]
        try:
            if mode == "fallback" and method.startswith("thread/"):
                raise KeyError(method)
            reply["result"] = rpc(method, request.get("params", {}))
        except KeyError:
            reply["error"] = {"code": -32601, "message": f"unknown method {method}"}
        except SubmissionNotQueued:
            reply["error"] = {
                "code": -32600,
                "message": "submission is no longer queued",
            }
        except EOFError:
            break
        print(json.dumps(reply), flush=True)
else:
    sys.exit(2)
