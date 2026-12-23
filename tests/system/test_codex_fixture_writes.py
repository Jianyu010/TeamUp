"""Concurrent fake Codex sessions must preserve every queue receipt and wake."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from tests._env import minimal_env
from tests.scenarios._shared_files import read_text, write_text
from tests.scenarios._stack import allow

SCRIPT = Path(__file__).resolve().parents[1] / "scenarios" / "_binding_codex.py"


def test_concurrent_codex_appends_keep_every_record(tmp_path):
    workers, per_worker = 8, 160
    start = Barrier(workers, timeout=allow(30))

    def submit(worker):
        requests = []
        for seq in range(per_worker):
            params = {
                "threadId": f"thread-{worker}",
                "clientUserMessageId": f"client-{worker}-{seq}",
                "input": [{"text": "x" * (512 + 2 * ((seq + worker) % 32))}],
            }
            requests.append({"id": seq, "method": "thread/queue/add", "params": params})
        stream = "".join(json.dumps(item) + "\n" for item in requests)
        start.wait()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(tmp_path), "load", "app-server"],
            input=stream,
            text=True,
            capture_output=True,
            env=minimal_env(home=tmp_path / f"home-{worker}"),
            timeout=allow(60),
            check=True,
        )
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        assert [row["id"] for row in replies] == list(range(per_worker))
        expected = {}
        for request, reply in zip(requests, replies, strict=True):
            params = request["params"]
            entry = reply["result"]["queuedSubmission"]
            assert entry["clientUserMessageId"] == params["clientUserMessageId"]
            assert entry["input"] == params["input"]
            expected[entry["id"]] = (
                params["threadId"],
                entry["clientUserMessageId"],
                entry["input"][0]["text"],
            )
        return expected

    with ThreadPoolExecutor(max_workers=workers) as pool:
        expected = {
            key: value
            for batch in pool.map(submit, range(workers))
            for key, value in batch.items()
        }
    assert len(expected) == workers * per_worker

    def read_log(name):
        raw = (tmp_path / name).read_bytes()
        assert raw.endswith(b"\n")
        rows = [json.loads(line) for line in raw.splitlines()]
        assert len(rows) == len(expected)
        return rows

    wakes = read_log("harness.jsonl")
    assert all(row["operation"] == "wake" for row in wakes)
    assert {
        row["submission_id"]: (row["thread"], row["client_id"], row["text"])
        for row in wakes
    } == expected
    assert {
        row["entry"]["id"]: (
            row["thread"],
            row["entry"]["clientUserMessageId"],
            row["entry"]["input"][0]["text"],
        )
        for row in read_log("submissions.jsonl")
    } == expected


HOLD = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from _shared_files import writer_lock
path = Path(sys.argv[2])
with writer_lock(path), path.open() as turn:
    print("open", flush=True)
    sys.stdin.readline()
    print(turn.read())
"""


def test_a_turn_changes_only_after_the_fake_codex_has_read_it(tmp_path):
    # Windows refuses to replace a file that another process has open.
    turn = tmp_path / "turn-1"
    write_text(turn, "inProgress")
    reader = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(SCRIPT.parent), str(turn)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=minimal_env(home=tmp_path),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert reader.stdout.readline() == "open\n"
            written = pool.submit(write_text, turn, "completed")
            with pytest.raises(TimeoutError):
                written.result(timeout=0.5)
            seen, _ = reader.communicate("\n", timeout=30)
            written.result(timeout=30)
        finally:
            reader.kill()
            reader.wait()
    assert seen == "inProgress\n"
    assert read_text(turn) == "completed"
