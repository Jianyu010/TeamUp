"""Disposable Codex CLI with a controlled queue and externally observed turns."""

import json
import sys
from pathlib import Path
from uuid import uuid4

directory, mode, *args = sys.argv[1:]
root = Path(directory)


def record(operation, **values):
    with (root / "harness.jsonl").open("a") as output:
        output.write(json.dumps({"operation": operation, **values}) + "\n")


def state(entry):
    path = root / f"turn-{entry['id']}"
    return path.read_text() if path.exists() else "queued"


def thread_submissions(thread):
    path = root / "submissions.jsonl"
    if not path.exists():
        return []
    rows = (json.loads(line) for line in path.read_text().split("\n")[:-1])
    return [row["entry"] for row in rows if row["thread"] == thread]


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
        with (root / "submissions.jsonl").open("a") as output:
            output.write(
                json.dumps({"thread": params["threadId"], "entry": entry}) + "\n"
            )
        record(
            "wake",
            text=params["input"][0]["text"],
            thread=params["threadId"],
            submission_id=entry["id"],
        )
        return {"queuedSubmission": entry}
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
        turns = [
            {
                "id": "unrelated",
                "status": "completed",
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
        for entry in thread_submissions(params["threadId"]):
            status = state(entry)
            if status in {"queued", "deleted"}:
                continue
            if params.get("itemsView") == "full":
                record("observed", state=status, submission_id=entry["id"])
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
        print(json.dumps(reply), flush=True)
else:
    sys.exit(2)
