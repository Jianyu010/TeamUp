"""Disposable Codex CLI with a controlled queue and externally observed turns."""

import json
import sys
from pathlib import Path

directory, mode, *args = sys.argv[1:]
root = Path(directory)


def record(operation, **values):
    with (root / "harness.jsonl").open("a") as output:
        output.write(json.dumps({"operation": operation, **values}) + "\n")


def snapshot():
    current = root / "turn-state"
    return current.read_text() if current.exists() else "queued"


def rpc(method, params):
    if method == "initialize":
        assert params["capabilities"]["experimentalApi"]
        return {"userAgent": "fixture", "platformFamily": "unix", "platformOs": "linux"}
    if method == "thread/queue/add":
        entry = {
            "id": "submission-" + params["clientUserMessageId"],
            "clientUserMessageId": params["clientUserMessageId"],
            "input": params["input"],
        }
        (root / "submitted.json").write_text(json.dumps(entry))
        record("wake", text=params["input"][0]["text"], thread=params["threadId"])
        return {"queuedSubmission": entry}
    path = root / "submitted.json"
    entry = json.loads(path.read_text()) if path.exists() else None
    state = snapshot()
    if method == "thread/queue/list":
        return {
            "data": [entry] if entry and state == "queued" else [],
            "nextCursor": None,
        }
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
        if entry and state != "queued":
            if params.get("itemsView") == "full":
                record("observed", state=state)
            turns.insert(
                0,
                {
                    "id": "active-wake",
                    "status": state,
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
        deleted = bool(
            entry and state == "queued" and entry["id"] == params["queuedSubmissionId"]
        )
        if deleted:
            path.unlink()
        return {"deleted": deleted}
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
