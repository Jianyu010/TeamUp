import asyncio
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _harness, _session_hook

THREAD = "00000000-0000-4000-8000-000000000007"
TAG = "teamup-wake-42-epoch-3"


def rpc_fixture(monkeypatch, dispatch):
    calls = []

    @asynccontextmanager
    async def rpc(command):
        async def call(method, params):
            assert params["threadId"] == THREAD
            calls.append((method, params))
            return dispatch(method, params)

        yield call

    monkeypatch.setattr(_harness, "_codex_rpc", rpc, raising=False)
    return calls


def test_queue_add_retains_exact_receipt_and_never_enqueues_a_resume_poke(monkeypatch):
    def dispatch(method, params):
        if method == "thread/queue/add":
            assert params["input"] == [{"type": "text", "text": "wake prompt"}]
            assert params["clientUserMessageId"] == TAG
            return {"queuedSubmission": {"id": "q7", "clientUserMessageId": TAG}}
        assert method in {"thread/queue/list", "thread/turns/list"}
        return {"data": []}

    calls = rpc_fixture(monkeypatch, dispatch)
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.submit_tracked(THREAD, "42-epoch-3", "wake prompt")) == {
        "status": "in_flight",
        "submission_id": "q7",
    }
    assert [method for method, _ in calls].count("thread/queue/add") == 1


@pytest.mark.parametrize("existing", ["queued", "running"])
def test_defers_to_existing_user_input(monkeypatch, existing):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": [{"id": "manual"}] if existing == "queued" else []}
        assert method == "thread/turns/list"
        return {"data": [{"id": "running", "status": "inProgress"}]}

    rpc_fixture(monkeypatch, dispatch)
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.submit_tracked(THREAD, 42, "msg")) == {"status": "busy"}


def test_retracts_only_its_submission_beyond_first_queue_page(monkeypatch):
    def dispatch(method, params):
        if method == "thread/queue/list":
            if "cursor" not in params:
                return {
                    "data": [{"id": "manual", "clientUserMessageId": "human"}],
                    "nextCursor": "after-manual",
                }
            assert params["cursor"] == "after-manual"
            return {"data": [{"id": "q7", "clientUserMessageId": TAG}]}
        assert method == "thread/queue/delete"
        assert params["queuedSubmissionId"] == "q7"
        return {"deleted": True}

    rpc_fixture(monkeypatch, dispatch)
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert (
        asyncio.run(driver.inspect_in_flight(THREAD, "42-epoch-3", "q7", retract=True))
        == "retracted"
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("completed", "completed"),
        ("inProgress", "in_progress"),
        ("interrupted", "ambiguous"),
        ("failed", "failed_turn"),
    ],
)
def test_matches_only_exact_paged_user_turn(monkeypatch, status, expected):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": []}
        assert method == "thread/turns/list"
        assert params["itemsView"] == "full"
        if "cursor" not in params:
            return {
                "data": [
                    {
                        "status": "completed",
                        "items": [
                            {"type": "agentMessage", "clientId": TAG},
                            {
                                "type": "userMessage",
                                "clientId": TAG + "-older",
                                "content": [{"text": "Event: 42,"}],
                            },
                        ],
                    }
                ],
                "nextCursor": "older",
            }
        assert params["cursor"] == "older"
        return {
            "data": [
                {"status": status, "items": [{"type": "userMessage", "clientId": TAG}]}
            ]
        }

    rpc_fixture(monkeypatch, dispatch)
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.inspect_in_flight(THREAD, "42-epoch-3", None)) == expected


@pytest.mark.parametrize("turns", [[], [{"status": "completed", "items": []}]])
def test_empty_or_unrelated_history_keeps_delivery_outstanding(monkeypatch, turns):
    rpc_fixture(
        monkeypatch, lambda m, p: {"data": [] if m == "thread/queue/list" else turns}
    )
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.inspect_in_flight(THREAD, 7, None)) == "ambiguous"


@pytest.mark.parametrize(
    ("fault", "status"),
    [
        ("thread/queue/list", "busy"),
        ("thread/turns/list", "busy"),
        ("thread/queue/add", "unknown"),
    ],
)
def test_transient_failure_preserves_submission_boundary(monkeypatch, fault, status):
    calls = rpc_fixture(monkeypatch, lambda m, p: dispatch(m))

    def dispatch(method):
        if method == fault:
            raise TimeoutError
        return {"data": []}

    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.submit_tracked(THREAD, 42, "msg")) == {"status": status}
    assert len([m for m, _ in calls if m == "thread/queue/add"]) == int(
        fault == "thread/queue/add"
    )


@pytest.mark.parametrize(
    ("supports_resume", "tag", "outcome", "include_resume"),
    [
        (True, 42, "in_flight", True),
        (False, "control-42-epoch-3", "in_flight", False),
        (True, "departure-42-epoch-3", "in_flight", False),
        (False, "catch-up-42-epoch-3", "untracked_notice", False),
    ],
)
def test_fallback_probes_resume_and_submits_once(
    tmp_path, supports_resume, tag, outcome, include_resume
):
    import sys

    log = tmp_path / "cli.jsonl"
    script = tmp_path / "cli.py"
    script.write_text(
        "import json, sys\n"
        f"log = {str(log)!r}\n"
        "args = sys.argv[1:]\n"
        "with open(log, 'a') as f: f.write(json.dumps(args) + '\\n')\n"
        "if args == ['queue', '--help']:\n"
        f" print('Usage: codex queue --thread ID --message TEXT' + {' --resume' if supports_resume else ''!r})\n"
    )
    driver = _harness.CodexDriver((sys.executable, str(script)), queue_tracking=False)
    assert (driver.delivery_mode, driver.max_in_flight) == ("queue", 1)
    result = asyncio.run(driver.submit_tracked(THREAD, tag, "wake prompt"))
    assert result["status"] == outcome
    runs = (
        [json.loads(line) for line in log.read_text().splitlines()]
        if log.exists()
        else []
    )
    writes = [args for args in runs if "--message" in args]
    if outcome == "in_flight":
        assert len(writes) == 1
        assert ("--resume" in writes[0]) == include_resume
        assert ["--disable", "daemon_auto_start"] == writes[0][1:3]
    else:
        assert writes == []


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("SessionStart", "register_session"),
        ("UserPromptSubmit", "register_session"),
        ("Stop", "turn_settled"),
        ("Interrupt", "turn_settled"),
    ],
)
def test_lifecycle_uses_passive_registration_and_only_signals_reconciliation(
    tmp_path, monkeypatch, event, expected
):
    calls = []

    async def call(socket_path, key, op, params, session):
        calls.append((op, params, session))

    install = SimpleNamespace(harness_instance_id="codex-local", binding_key="private")
    monkeypatch.setattr(
        _session_hook,
        "read_config",
        lambda p: SimpleNamespace(socket_path="client", installs=[install]),
    )
    monkeypatch.setattr(_session_hook, "call", call)
    payload = {
        "hook_event_name": event,
        "cwd": str(tmp_path),
        "session_id": THREAD,
        "prompt": "private text",
        "transcript_path": "private/path",
    }
    asyncio.run(
        _session_hook.register_session(
            None,
            "codex-local",
            io.BytesIO(json.dumps(payload).encode()),
            kind="codex",
            workspace=tmp_path,
        )
    )
    [(op, params, session)] = calls
    assert op == expected
    assert session == {"kind": "codex", "id": THREAD}
    if expected == "turn_settled":
        assert params == {"outcome": "completed" if event == "Stop" else "interrupted"}
    else:
        assert set(params) == {"name", "description"}


def test_rpc_reply_lost_after_add_is_recoverable_without_a_second_write(tmp_path):
    import sys

    script = tmp_path / "cli.py"
    script.write_text(
        """import json, sys
from pathlib import Path
root = Path(__file__).parent
assert sys.argv[1] == "app-server"
queue = root / "queue"
def respond(req, result):
    print(json.dumps({"id": req["id"], "result": result}), flush=True)
ready = False
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    if method == "initialize":
        assert req["params"]["capabilities"]["experimentalApi"] is True
        respond(req, {"padding": "x" * 100000})
    elif method == "initialized":
        ready = True
    else:
        assert ready
        with (root / "rpc.log").open("a") as f:
            f.write(method + "\\n")
        if method == "thread/queue/list":
            respond(req, {"data": [json.loads(queue.read_text())] if queue.exists() else []})
        elif method == "thread/turns/list":
            respond(req, {"data": []})
        elif method == "thread/queue/add":
            queue.write_text(json.dumps({"id": "q8", "clientUserMessageId": req["params"]["clientUserMessageId"]}))
            sys.exit(0)
        elif method == "thread/queue/delete":
            assert req["params"]["queuedSubmissionId"] == "q8"
            queue.unlink()
            respond(req, {"deleted": True})
"""
    )
    driver = _harness.CodexDriver((sys.executable, str(script)), queue_tracking=True)

    async def scenario():
        assert await driver.submit_tracked(THREAD, 9, "wake") == {"status": "unknown"}
        assert await driver.inspect_in_flight(THREAD, 9, None) == "queued"
        assert (
            await driver.inspect_in_flight(THREAD, 9, None, retract=True) == "retracted"
        )

    asyncio.run(scenario())
    assert (tmp_path / "rpc.log").read_text().splitlines().count(
        "thread/queue/add"
    ) == 1


def test_definitively_unsupported_rpc_falls_back_once_and_preserves_cli_timeout(
    tmp_path, monkeypatch
):
    import sys

    script = tmp_path / "cli.py"
    script.write_text(
        """import json, sys, time
from pathlib import Path
root = Path(__file__).parent
if sys.argv[1:] == ["queue", "--help"]:
    print("queue --thread ID --message TEXT")
elif sys.argv[1] == "queue":
    assert "--resume" not in sys.argv
    with (root / "submitted").open("a") as f:
        f.write("wake\\n")
    time.sleep(30)
else:
    assert sys.argv[1] == "app-server"
    for line in sys.stdin:
        req = json.loads(line)
        if req["method"] == "initialize":
            print(json.dumps({"id":req["id"], "result":{}}), flush=True)
        elif req["method"] != "initialized":
            print(json.dumps({"id":req["id"], "error":{"code":-32601,"message":"method not found"}}), flush=True)
"""
    )
    monkeypatch.setattr(_harness, "CODEX_TIMEOUT", 0.2)
    driver = _harness.CodexDriver((sys.executable, str(script)), queue_tracking=True)
    assert asyncio.run(driver.submit_tracked(THREAD, 9, "wake")) == {
        "status": "unknown"
    }
    assert asyncio.run(driver.inspect_in_flight(THREAD, 9, None)) == "unsupported"
    assert (tmp_path / "submitted").read_text().splitlines() == ["wake"]


def test_killed_cli_cannot_report_a_definite_rejection(monkeypatch):
    from unittest.mock import AsyncMock

    killed_process = SimpleNamespace(returncode=-9, wait=AsyncMock(return_value=-9))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=killed_process)
    )
    assert asyncio.run(_harness.submit_codex(("codex",), THREAD, None, "wake")) is None


def test_unavailable_and_invalid_legacy_driver_targets_reject_without_help(tmp_path):
    driver = _harness.CodexDriver((str(tmp_path / "missing"),), queue_tracking=False)
    assert asyncio.run(driver(THREAD, None, "wake")) is False
    assert asyncio.run(driver("invalid thread", None, "wake")) is False


def test_custom_queue_without_help_can_submit_without_resume(tmp_path):
    import sys

    script = tmp_path / "queue-wrapper.py"
    script.write_text(
        """import sys
from pathlib import Path
if "--help" in sys.argv:
    sys.exit(2)
assert "--resume" not in sys.argv
assert sys.argv[1] == "queue" and "--message" in sys.argv
Path(__file__).with_suffix(".called").write_text(sys.argv[-1])
"""
    )
    driver = _harness.CodexDriver((sys.executable, str(script)), queue_tracking=False)
    assert (
        asyncio.run(driver.submit_tracked(THREAD, 17, "wake"))["status"] == "in_flight"
    )
    assert script.with_suffix(".called").read_text() == "wake"


def test_handoff_prompt_preserves_reply_key_and_explains_no_reply_receipt():
    notice = {
        "event_id": 23,
        "message_id": 87,
        "room_id": THREAD,
        "sender_member_id": THREAD,
    }
    message = {"text": "Please review."}
    board = {"version": 1, "rules": "", "protocol": ""}
    prompt = _harness.wake_prompt(
        notice, "QA", "Standup", message, board, redelivered=True
    )
    banner = next(
        line for line in prompt.splitlines() if "Re-delivered after binding switch" in line
    )
    assert 'client_message_id "wake-23"' in banner
    assert "wake_event_id 23" in banner
    initial = _harness.wake_prompt(
        notice, "QA", "Standup", message, board, handling_supported=True
    )
    assert "wake_event_id 23" in initial
    legacy = _harness.wake_prompt(notice, "QA", "Standup", message, board)
    assert "wake_event_id" not in legacy
    assert "complete_event_ids" not in legacy
    assert (
        "teamup_notifications" in prompt
        and "complete_event_ids" in prompt
        and "[23]" in prompt
    )


@pytest.mark.parametrize("value", [False, True, None, "true", 1])
def test_codex_queue_tracking_is_an_optional_boolean(tmp_path, value):
    from teamup_client._config import ConfigError, read_config

    cfg = tmp_path / "client.json"
    base = {
        "server_url": "http://127.0.0.1:7891",
        "socket_path": str(tmp_path / "sock"),
        "bindings": [],
    }
    cfg.write_text(json.dumps(base))
    cfg.chmod(0o600)
    assert read_config(cfg).codex_queue_tracking is None
    cfg.write_text(json.dumps({**base, "codex_queue_tracking": value}))
    if type(value) is bool:
        assert read_config(cfg).codex_queue_tracking is value
    else:
        with pytest.raises(ConfigError, match="codex_queue_tracking"):
            read_config(cfg)


def test_cancelled_rpc_reaps_observer_after_ambiguous_queue_add(monkeypatch, tmp_path):
    import sys

    started = tmp_path / "queue-add-started"
    script = tmp_path / "cli.py"
    script.write_text(
        """import json, sys, time
from pathlib import Path
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    if req["method"] == "thread/queue/add":
        Path(sys.argv[1]).touch()
        time.sleep(30)
    print(json.dumps({"id": req["id"], "result": {"data":[]}}), flush=True)
"""
    )
    processes = []
    create_process = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        process = await create_process(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    driver = _harness.CodexDriver(
        (sys.executable, str(script), str(started)), queue_tracking=True
    )

    async def run():
        task = asyncio.create_task(driver.submit_tracked(THREAD, 41, "wake"))
        async with asyncio.timeout(3):
            while not started.exists():
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert len(processes) == 1 and processes[0].returncode is not None

    asyncio.run(run())


def test_old_completed_turn_cannot_release_a_new_attempt_of_the_same_event(monkeypatch):
    from teamup_client._notices import CodexSlot

    slot = CodexSlot(
        "current-profile", 4, "mention", 23, "submitting", None, True, False, 2
    )
    previous = (
        slot._replace(scope="another-profile"),
        slot._replace(epoch=3),
        slot._replace(attempt=1),
    )
    turns = [
        {
            "status": "completed",
            "items": [{"type": "userMessage", "clientId": f"teamup-wake-{old.marker}"}],
        }
        for old in previous
    ]
    rpc_fixture(
        monkeypatch,
        lambda method, params: {"data": turns if method == "thread/turns/list" else []},
    )
    driver = _harness.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert (
        asyncio.run(driver.inspect_in_flight(THREAD, slot.marker, None)) == "ambiguous"
    )
    turns.append(
        {
            "status": "completed",
            "items": [
                {"type": "userMessage", "clientId": f"teamup-wake-{slot.marker}"}
            ],
        }
    )
    assert (
        asyncio.run(driver.inspect_in_flight(THREAD, slot.marker, None)) == "completed"
    )
