import asyncio
import hashlib
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _session_hook
from teamup_client.wake_driver import WakeObservation
from teamup_harnesses import codex as codex_adapter
from teamup_harnesses import drivers

from tests._env import PROCESS_START_TIMEOUT

THREAD = "00000000-0000-4000-8000-000000000007"
TAG = "teamup-wake-42-epoch-3"
BATCH_MARKER = "batch-42-epoch-3"
BATCH_CLIENT_ID = f"teamup-wake-{BATCH_MARKER}"
BATCH_TEXT = "Wake batch\nPreserve the body: 测试\n"


@pytest.fixture
def codex_profiles(tmp_path):
    """Match the UTF-8 Codex wire and preserve queued text across host locales."""
    import sys

    homes = [tmp_path / "primary", tmp_path / "secondary"]
    threads = [THREAD, "00000000-0000-4000-8000-000000000008"]
    for home, address in zip(homes, threads, strict=True):
        home.mkdir()
        (home / "thread").write_text(address, encoding="utf-8")
    script = tmp_path / "codex.py"
    script.write_text(
        """import json, os, sys
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
address = (home / "thread").read_text(encoding="utf-8")
queue = home / "queue"
if sys.argv[1] == "queue":
    has_resume = not (home / "no-resume").exists()
    if sys.argv[2:] == ["--help"]:
        print("queue --resume --thread ID" if has_resume else "queue --thread ID")
    else:
        assert ("--resume" in sys.argv) == has_resume or sys.argv[-1] == "displaced"
        assert sys.argv[sys.argv.index("--thread") + 1] == address
        (home / "cli").write_text(sys.argv[sys.argv.index("--message") + 1], encoding="utf-8")
    sys.exit(0)
for line in sys.stdin.buffer:
    request = json.loads(line.decode("utf-8"))
    if "id" not in request:
        continue
    method = request["method"]
    params = request["params"]
    result, error = {}, None
    if method != "initialize":
        if method == "thread/read":
            if (home / "unavailable").exists():
                error = {"code": -32603, "message": "temporary failure"}
            elif params["threadId"] == address:
                result = {"thread": {"id": address}}
            else:
                error = {"code": -32600, "message": "thread not loaded: " + params["threadId"]}
        else:
            assert params["threadId"] == address
            if method == "thread/queue/list" and (home / "no-queue-rpc").exists():
                error = {"code": -32601, "message": "method not found"}
            elif method == "thread/queue/list":
                result = {"data": [json.loads(queue.read_text(encoding="utf-8"))] if queue.exists() else []}
            elif method == "thread/queue/add":
                item = {"id": "q7", "clientUserMessageId": params["clientUserMessageId"],
                        "input": params["input"]}
                queue.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
                result = {"queuedSubmission": item}
            elif method == "thread/queue/update":
                item = json.loads(queue.read_text(encoding="utf-8"))
                assert params["queuedSubmissionId"] == item["id"]
                item["input"] = params["input"]
                queue.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
                result = {"queuedSubmission": item}
            elif method == "thread/queue/delete" and (home / "no-delete").exists():
                error = {"code": -32601, "message": "method not found"}
            elif method == "thread/queue/delete":
                assert json.loads(queue.read_text(encoding="utf-8"))["id"] == params["queuedSubmissionId"]
                queue.unlink()
                result = {"deleted": True}
            elif method == "thread/turns/list" and (home / "no-turns").exists():
                error = {"code": -32601, "message": "method not found"}
            elif method == "thread/turns/list":
                result = {"data": []}
            else:
                raise AssertionError(method)
    payload = {"error": error} if error else {"result": result}
    print(json.dumps({"id": request["id"], **payload}), flush=True)
""",
        encoding="utf-8",
    )
    return (sys.executable, str(script)), homes, threads


def test_codex_queue_operations_use_the_thread_home(codex_profiles):
    command, homes, threads = codex_profiles
    driver = drivers(
        command, codex_homes=tuple(homes), codex_queue_tracking=True
    )

    async def run():
        codex = driver["codex"]
        updated = BATCH_TEXT + "second mention"
        for address in threads:
            assert await codex.submit_batch(address, BATCH_MARKER, BATCH_TEXT) == {
                "status": "in_flight",
                "submission_id": "q7",
            }
            assert await codex.update_batch(address, BATCH_MARKER, "q7", updated) == "updated"
        for home, address in zip(homes, threads, strict=True):
            queue = home / "queue"
            assert json.loads(queue.read_text(encoding="utf-8")) == {
                "id": "q7",
                "clientUserMessageId": BATCH_CLIENT_ID,
                "input": [{"type": "text", "text": updated}],
            }
            digest = hashlib.sha256(updated.encode()).hexdigest()
            assert await codex.inspect_batch(address, BATCH_MARKER, "q7") == WakeObservation(
                "queued", digest, "q7"
            )
            assert await codex.inspect_batch(address, BATCH_MARKER, "q7", retract=True) == WakeObservation(
                "retracted", digest, "q7"
            )
            assert not queue.exists()
            assert await codex.submit_notice(address, None, "displaced")
            assert (home / "cli").read_text(encoding="utf-8") == "displaced"

    asyncio.run(run())


@pytest.mark.parametrize("other", ["missing", "duplicate", "unavailable"])
def test_codex_only_routes_to_a_unique_verified_home(codex_profiles, other):
    command, homes, threads = codex_profiles
    if other == "duplicate":
        (homes[1] / "thread").write_text(threads[0], encoding="utf-8")
    if other == "unavailable":
        (homes[1] / "unavailable").touch()
    driver = codex_adapter.CodexDriver(command, queue_tracking=True, homes=homes)
    address = "00000000-0000-4000-8000-000000000009" if other == "missing" else threads[0]
    assert asyncio.run(driver.submit_batch(address, BATCH_MARKER, BATCH_TEXT)) == {
        "status": "busy"
    }
    assert all(not (home / "queue").exists() for home in homes)


def test_codex_cli_fallback_stays_in_the_verified_profile(codex_profiles):
    command, homes, threads = codex_profiles
    (homes[1] / "no-queue-rpc").touch()
    driver = codex_adapter.CodexDriver(command, queue_tracking=True, homes=homes)

    async def run():
        assert await driver.submit_tracked(threads[1], 42, "fallback 测试") == {
            "status": "in_flight",
            "submission_id": None,
        }
        assert (homes[1] / "cli").read_text(encoding="utf-8") == "fallback 测试"
        assert not (homes[0] / "cli").exists()
        assert await driver.submit_batch(threads[0], BATCH_MARKER, BATCH_TEXT) == {
            "status": "in_flight",
            "submission_id": "q7",
        }
        queued = json.loads((homes[0] / "queue").read_text(encoding="utf-8"))
        assert queued["input"] == [{"type": "text", "text": BATCH_TEXT}]

    asyncio.run(run())


def test_profiles_probe_cli_resume_independently(codex_profiles):
    command, homes, threads = codex_profiles
    (homes[1] / "no-resume").touch()
    driver = codex_adapter.CodexDriver(command, homes=homes)

    async def run():
        for address in threads:
            assert (await driver.submit_tracked(address, 42, "fallback"))["status"] == "in_flight"

    asyncio.run(run())


def test_unsupported_delete_keeps_queued_batch_observable(codex_profiles):
    command, homes, threads = codex_profiles
    (homes[1] / "no-delete").touch()
    driver = codex_adapter.CodexDriver(command, queue_tracking=True, homes=homes)

    async def run():
        address = threads[1]
        added = await driver.submit_batch(address, BATCH_MARKER, BATCH_TEXT)
        submission_id = added["submission_id"]
        await driver.inspect_batch(address, BATCH_MARKER, submission_id, retract=True)
        assert await driver.inspect_batch(address, BATCH_MARKER, submission_id) == WakeObservation(
            "queued", hashlib.sha256(BATCH_TEXT.encode()).hexdigest(), submission_id
        )
        assert await driver.update_batch(address, BATCH_MARKER, submission_id, "updated") == (
            "updated"
        )

    asyncio.run(run())


def test_upgrading_old_cli_slots_waits_for_an_empty_routed_queue(codex_profiles):
    command, homes, threads = codex_profiles
    driver = codex_adapter.CodexDriver(command, queue_tracking=True, homes=homes)
    queue = homes[1] / "queue"
    queue.write_text(json.dumps(queued_batch(client_id="other-input")), encoding="utf-8")

    async def run():
        assert await driver.inspect_in_flight(threads[1], "legacy", None) == "ambiguous"
        assert not await driver.untracked_queue_empty(threads[1])
        queue.unlink()
        assert await driver.inspect_in_flight(threads[1], "legacy", None) == "untracked_empty"
        assert await driver.inspect_in_flight(threads[1], "legacy", "q7") == "ambiguous"
        (homes[1] / "no-turns").touch()
        assert await driver.inspect_in_flight(threads[1], "legacy", None) == "ambiguous"
        assert await driver.untracked_queue_empty(threads[1])

    asyncio.run(run())


def rpc_fixture(monkeypatch, dispatch):
    calls = []

    @asynccontextmanager
    async def rpc(command, *, home=None):
        async def call(method, params):
            assert params["threadId"] == THREAD
            calls.append((method, params))
            return dispatch(method, params)

        yield call

    monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc, raising=False)
    return calls


def queued_batch(text=BATCH_TEXT, *, submission_id="q7", client_id=BATCH_CLIENT_ID):
    return {
        "id": submission_id,
        "clientUserMessageId": client_id,
        "input": [{"type": "text", "text": text, "text_elements": []}],
        "responsesapiClientMetadata": None,
    }


def test_batch_queues_behind_an_active_turn_without_inspecting_turn_status(monkeypatch):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": []}
        if method == "thread/turns/list":
            return {"data": [{"status": "inProgress"}]}
        assert method == "thread/queue/add"
        assert params["clientUserMessageId"] == BATCH_CLIENT_ID
        assert params["input"] == [{"type": "text", "text": BATCH_TEXT}]
        return {"queuedSubmission": queued_batch()}

    calls = rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert driver.batch_tracking_available
    assert driver.batch_updates_available
    assert asyncio.run(driver.submit_batch(THREAD, BATCH_MARKER, BATCH_TEXT)) == {
        "status": "in_flight",
        "submission_id": "q7",
    }
    assert [method for method, _ in calls] == ["thread/queue/list", "thread/queue/add"]


def test_batch_leaves_existing_human_queue_item_alone(monkeypatch):
    calls = rpc_fixture(monkeypatch, lambda m, p: {"data": [{"id": "human"}]})
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.submit_batch(THREAD, BATCH_MARKER, BATCH_TEXT)) == {
        "status": "busy"
    }
    assert [method for method, _ in calls] == ["thread/queue/list"]


@pytest.mark.parametrize("update", [False, True], ids=["add", "update"])
def test_batch_rechecks_permission_after_waiting_for_queue_preflight(monkeypatch, update):
    async def scenario():
        preflight_started = asyncio.Event()
        release_preflight = asyncio.Event()
        permitted = True
        calls = []

        @asynccontextmanager
        async def rpc(command, *, home=None):
            async def request(method, params):
                calls.append(method)
                assert method == "thread/queue/list"
                preflight_started.set()
                await release_preflight.wait()
                return {"data": [queued_batch("previous input")] if update else []}

            yield request

        def can_write():
            return permitted

        monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
        driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
        if update:
            write = driver.update_batch(
                THREAD, BATCH_MARKER, "q7", BATCH_TEXT, permitted=can_write
            )
            expected = "blocked"
        else:
            write = driver.submit_batch(
                THREAD, BATCH_MARKER, BATCH_TEXT, permitted=can_write
            )
            expected = {"status": "busy"}
        async with asyncio.timeout(2):
            task = asyncio.create_task(write)
            await preflight_started.wait()
            permitted = False
            release_preflight.set()
            assert await task == expected
        assert calls == ["thread/queue/list"]

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_tracking", [False, True], ids=["cli", "rpc"])
def test_tracked_wake_rechecks_permission_after_preflight(monkeypatch, queue_tracking):
    async def scenario():
        preflight_started = asyncio.Event()
        release_preflight = asyncio.Event()
        permitted = True

        async def wait_for_owner():
            preflight_started.set()
            await release_preflight.wait()

        @asynccontextmanager
        async def rpc(command, *, home=None):
            async def request(method, params):
                if method == "thread/turns/list":
                    await wait_for_owner()
                assert method in {"thread/queue/list", "thread/turns/list"}
                return {"data": []}

            yield request

        async def help_probe(command, subcommand, *, home=None):
            await wait_for_owner()
            return 0, "--resume"

        async def spawn(*args, **kwargs):
            pytest.fail("Codex received private text after permission was revoked")

        monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
        monkeypatch.setattr(codex_adapter, "_codex_help", help_probe)
        monkeypatch.setattr(codex_adapter.asyncio, "create_subprocess_exec", spawn)
        driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=queue_tracking)
        async with asyncio.timeout(2):
            submit = asyncio.create_task(driver.submit_tracked(
                THREAD, "dm-42", "private text", permitted=lambda: permitted,
            ))
            await asyncio.wait(
                {submit, asyncio.create_task(preflight_started.wait())},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if submit.done():
                await submit
            permitted = False
            release_preflight.set()
            assert await submit == {"status": "busy"}

    asyncio.run(scenario())


@pytest.mark.parametrize("accepted,status", [(True, "submitted"), (None, "unknown_untracked")])
def test_codex_cli_fallback_exposes_only_reference_text(monkeypatch, accepted, status):
    started = []

    async def help_probe(command, subcommand, *, home=None):
        return 0, "--resume"

    async def submit(command, address, token, text, *, resume, home):
        assert text == "Read DM message 42"
        assert started == ["reference"]
        return accepted

    monkeypatch.setattr(codex_adapter, "_codex_help", help_probe)
    monkeypatch.setattr(codex_adapter, "submit_codex", submit)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=False)
    def private_write():
        pytest.fail("The CLI fallback cannot begin a private write")

    def reference_write():
        started.append("reference")
        return True

    assert asyncio.run(driver.submit_tracked(
        THREAD, "dm-42", "private message", permitted=private_write,
        fallback_text="Read DM message 42", begin_fallback_write=reference_write,
    )) == {"status": status}


@pytest.mark.parametrize("fault", ["unsupported", "lost", "mismatched_input"])
def test_batch_add_does_not_retry_or_use_cli(monkeypatch, fault):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": []}
        assert method == "thread/queue/add"
        if fault == "unsupported":
            raise codex_adapter._UnsupportedCodexRpc
        if fault == "lost":
            raise TimeoutError
        return {"queuedSubmission": queued_batch("different input")}

    calls = rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.submit_batch(THREAD, BATCH_MARKER, BATCH_TEXT)) == {
        "status": "unsupported" if fault == "unsupported" else "unknown"
    }
    assert driver.batch_tracking_available is (fault != "unsupported")
    assert [method for method, _ in calls] == ["thread/queue/list", "thread/queue/add"]


@pytest.mark.parametrize(
    ("receipt", "outcome"),
    [
        ("success", "updated"),
        ("unsupported", "unsupported"),
        ("stale", "ambiguous"),
        ("lost", "ambiguous"),
        ("mismatched_input", "ambiguous"),
        ("mismatched_id", "ambiguous"),
        ("mismatched_marker", "ambiguous"),
    ],
)
def test_batch_update_replaces_only_the_exact_queued_submission(
    monkeypatch, receipt, outcome
):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": [queued_batch("previous input")]}
        assert method == "thread/queue/update"
        assert params == {
            "threadId": THREAD,
            "queuedSubmissionId": "q7",
            "input": [{"type": "text", "text": BATCH_TEXT}],
        }
        if receipt == "unsupported":
            raise codex_adapter._UnsupportedCodexRpc
        if receipt == "stale":
            raise codex_adapter._CodexRpcError(-32602, "queued submission not found")
        if receipt == "lost":
            raise TimeoutError
        return {
            "queuedSubmission": queued_batch(
                "previous input" if receipt == "mismatched_input" else BATCH_TEXT,
                submission_id="q9" if receipt == "mismatched_id" else "q7",
                client_id="another-client"
                if receipt == "mismatched_marker"
                else BATCH_CLIENT_ID,
            )
        }

    calls = rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert (
        asyncio.run(driver.update_batch(THREAD, BATCH_MARKER, "q7", BATCH_TEXT))
        == outcome
    )
    assert driver.batch_tracking_available
    assert driver.batch_updates_available is (receipt != "unsupported")
    assert [method for method, _ in calls] == [
        "thread/queue/list",
        "thread/queue/update",
    ]


@pytest.mark.parametrize("submission_id", [None, "q-human"])
def test_batch_update_leaves_uncorrelated_items_alone(monkeypatch, submission_id):
    calls = rpc_fixture(
        monkeypatch,
        lambda m, p: {
            "data": [queued_batch(client_id="human", submission_id="q-human")]
        },
    )
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert (
        asyncio.run(
            driver.update_batch(THREAD, BATCH_MARKER, submission_id, BATCH_TEXT)
        )
        == "ambiguous"
    )
    assert all(method == "thread/queue/list" for method, _ in calls)


@pytest.mark.parametrize("submission_id", ["q7", None, "q-mismatch"])
def test_batch_inspection_recovers_exact_queued_input(monkeypatch, submission_id):
    def dispatch(method, params):
        assert method == "thread/queue/list"
        if "cursor" not in params:
            return {
                "data": [queued_batch(client_id="human", submission_id="q8")],
                "nextCursor": "teamup-page",
            }
        assert params["cursor"] == "teamup-page"
        return {"data": [queued_batch()]}

    rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    expected = WakeObservation("queued", hashlib.sha256(BATCH_TEXT.encode()).hexdigest(), "q7")
    if submission_id == "q-mismatch":
        expected = WakeObservation("ambiguous")
    assert (
        asyncio.run(driver.inspect_batch(THREAD, BATCH_MARKER, submission_id))
        == expected
    )


@pytest.mark.parametrize("race", ["steer_before_update", "steer_during_delete"])
def test_batch_inspection_correlates_turn_input_after_queue_consumption(
    monkeypatch, race
):
    queued = race == "steer_during_delete"
    previous_text = "prior batch only\n"

    def dispatch(method, params):
        if method == "thread/queue/list":
            return {"data": [queued_batch(previous_text)] if queued else []}
        if method == "thread/queue/delete":
            assert queued and params["queuedSubmissionId"] == "q7"
            return {"deleted": False}
        assert method == "thread/turns/list"
        assert params["itemsView"] == "full"
        return {
            "data": [
                {
                    "status": "completed",
                    "items": [
                        {
                            "type": "agentMessage",
                            "clientId": BATCH_CLIENT_ID,
                            "text": BATCH_TEXT,
                        },
                        {
                            "type": "userMessage",
                            "clientId": BATCH_CLIENT_ID + "-older",
                            "content": queued_batch()["input"],
                        },
                        {
                            "type": "userMessage",
                            "clientId": BATCH_CLIENT_ID,
                            "content": queued_batch(previous_text)["input"],
                        },
                    ],
                }
            ]
        }

    rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(
        driver.inspect_batch(THREAD, BATCH_MARKER, "q7", retract=queued)
    ) == WakeObservation(
        "completed",
        hashlib.sha256(previous_text.encode()).hexdigest(),
        digest_without_final_lf=hashlib.sha256(previous_text[:-1].encode()).hexdigest(),
    )


@pytest.mark.parametrize("kind", ["queue", "turn"])
def test_batch_inspection_rejects_correlated_input_that_cannot_be_fingerprinted(
    monkeypatch, kind
):
    def dispatch(method, params):
        if method == "thread/queue/list":
            return {
                "data": [{**queued_batch(), "input": None}] if kind == "queue" else []
            }
        assert method == "thread/turns/list"
        return {
            "data": [
                {
                    "status": "completed",
                    "items": [
                        {
                            "type": "userMessage",
                            "clientId": BATCH_CLIENT_ID,
                            "content": [{"type": "image"}],
                        },
                    ],
                }
            ]
        }

    rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.inspect_batch(THREAD, BATCH_MARKER, "q7")) == WakeObservation("ambiguous")


def test_queue_add_retains_exact_receipt_and_never_enqueues_a_resume_poke(monkeypatch):
    def dispatch(method, params):
        if method == "thread/queue/add":
            assert params["input"] == [{"type": "text", "text": "wake prompt"}]
            assert params["clientUserMessageId"] == TAG
            return {"queuedSubmission": {"id": "q7", "clientUserMessageId": TAG}}
        assert method in {"thread/queue/list", "thread/turns/list"}
        return {"data": []}

    calls = rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    assert asyncio.run(driver.inspect_in_flight(THREAD, "42-epoch-3", None)) == expected


@pytest.mark.parametrize("turns", [[], [{"status": "completed", "items": []}]])
def test_empty_or_unrelated_history_keeps_delivery_outstanding(monkeypatch, turns):
    rpc_fixture(
        monkeypatch, lambda m, p: {"data": [] if m == "thread/queue/list" else turns}
    )
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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

    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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
        "with open(log, 'a', encoding='utf-8') as f: f.write(json.dumps(args) + '\\n')\n"
        "if args == ['queue', '--help']:\n"
        f" print('Usage: codex queue --thread ID --message TEXT' + {' --resume' if supports_resume else ''!r})\n",
        encoding="utf-8",
    )
    driver = codex_adapter.CodexDriver((sys.executable, str(script)), queue_tracking=False)
    assert (driver.delivery_mode, driver.max_in_flight) == ("queue", 1)
    result = asyncio.run(driver.submit_tracked(THREAD, tag, "wake prompt"))
    assert result["status"] == outcome
    runs = (
        [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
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
        # The folder stays in the Client, for the owner's list (docs/modules/joining.md, "Seeing who joined").
        assert set(params) == {"name", "description", "folder"}
        assert params["folder"] == str(tmp_path)


@pytest.mark.parametrize("operation", ["legacy_add", "batch_add", "batch_update"])
def test_lost_rpc_reply_is_recoverable_without_a_second_write(tmp_path, operation):
    import sys

    script = tmp_path / "cli.py"
    if operation == "batch_update":
        (tmp_path / "queue").write_text(json.dumps(queued_batch("previous batch")), encoding="utf-8")
    script.write_text(
        """import json, sys
from pathlib import Path
root = Path(__file__).parent
assert sys.argv[1] == "app-server"
queue = root / "queue"
def respond(req, result):
    print(json.dumps({"id": req["id"], "result": result}), flush=True)
ready = False
for line in sys.stdin.buffer:
    req = json.loads(line.decode("utf-8"))
    method = req["method"]
    if method == "initialize":
        assert req["params"]["capabilities"]["experimentalApi"] is True
        respond(req, {"padding": "x" * 100000})
    elif method == "initialized":
        ready = True
    else:
        assert ready
        with (root / "rpc.log").open("a", encoding="utf-8") as f:
            f.write(method + "\\n")
        if method == "thread/queue/list":
            respond(req, {"data": [json.loads(queue.read_text(encoding="utf-8"))] if queue.exists() else []})
        elif method == "thread/turns/list":
            respond(req, {"data": []})
        elif method == "thread/queue/add":
            queue.write_text(json.dumps({
                "id": "q8",
                "clientUserMessageId": req["params"]["clientUserMessageId"],
                "input": req["params"]["input"],
            }), encoding="utf-8")
            sys.exit(0)
        elif method == "thread/queue/update":
            queued = json.loads(queue.read_text(encoding="utf-8"))
            assert req["params"]["queuedSubmissionId"] == queued["id"]
            queued["input"] = req["params"]["input"]
            queue.write_text(json.dumps(queued), encoding="utf-8")
            sys.exit(0)
        elif method == "thread/queue/delete":
            assert req["params"]["queuedSubmissionId"] == json.loads(queue.read_text(encoding="utf-8"))["id"]
            queue.unlink()
            respond(req, {"deleted": True})
""",
        encoding="utf-8",
    )
    driver = codex_adapter.CodexDriver((sys.executable, str(script)), queue_tracking=True)

    async def scenario():
        if operation == "legacy_add":
            assert await driver.submit_tracked(THREAD, 9, "wake") == {
                "status": "unknown"
            }
            assert await driver.inspect_in_flight(THREAD, 9, None) == "queued"
            assert (
                await driver.inspect_in_flight(THREAD, 9, None, retract=True)
                == "retracted"
            )
            return
        if operation == "batch_add":
            assert await driver.submit_batch(THREAD, BATCH_MARKER, BATCH_TEXT) == {
                "status": "unknown"
            }
            submission_id = None
        else:
            submission_id = "q7"
            assert (
                await driver.update_batch(
                    THREAD, BATCH_MARKER, submission_id, BATCH_TEXT
                )
                == "ambiguous"
            )
        digest = hashlib.sha256(BATCH_TEXT.encode()).hexdigest()
        observed_id = "q8" if operation == "batch_add" else "q7"
        assert await driver.inspect_batch(THREAD, BATCH_MARKER, submission_id) == WakeObservation(
            "queued",
            digest,
            observed_id,
        )
        assert await driver.inspect_batch(
            THREAD, BATCH_MARKER, submission_id, retract=True
        ) == WakeObservation("retracted", digest, observed_id)

    asyncio.run(scenario())
    methods = (tmp_path / "rpc.log").read_text(encoding="utf-8").splitlines()
    writes = [
        method
        for method in methods
        if method in {"thread/queue/add", "thread/queue/update"}
    ]
    assert writes == [
        "thread/queue/update" if operation == "batch_update" else "thread/queue/add"
    ]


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
    with (root / "submitted").open("a", encoding="utf-8") as f:
        f.write("wake\\n")
    time.sleep(30)
else:
    assert sys.argv[1] == "app-server"
    for line in sys.stdin.buffer:
        req = json.loads(line.decode("utf-8"))
        if req["method"] == "initialize":
            print(json.dumps({"id":req["id"], "result":{}}), flush=True)
        elif req["method"] != "initialized":
            print(json.dumps({"id":req["id"], "error":{"code":-32601,"message":"method not found"}}), flush=True)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_adapter, "CODEX_TIMEOUT", 0.2)
    driver = codex_adapter.CodexDriver((sys.executable, str(script)), queue_tracking=True)
    assert asyncio.run(driver.submit_tracked(THREAD, 9, "wake")) == {
        "status": "unknown"
    }
    assert asyncio.run(driver.inspect_in_flight(THREAD, 9, None)) == "unsupported"
    assert (tmp_path / "submitted").read_text(encoding="utf-8").splitlines() == ["wake"]


def test_killed_cli_cannot_report_a_definite_rejection(monkeypatch):
    from unittest.mock import AsyncMock

    killed_process = SimpleNamespace(returncode=-9, wait=AsyncMock(return_value=-9))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=killed_process)
    )
    assert asyncio.run(codex_adapter.submit_codex(("codex",), THREAD, None, "wake")) is None


def test_unavailable_and_invalid_legacy_driver_targets_reject_without_help(tmp_path):
    driver = codex_adapter.CodexDriver((str(tmp_path / "missing"),), queue_tracking=False)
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
Path(__file__).with_suffix(".called").write_text(sys.argv[-1], encoding="utf-8")
""",
        encoding="utf-8",
    )
    driver = codex_adapter.CodexDriver((sys.executable, str(script)), queue_tracking=False)
    assert (
        asyncio.run(driver.submit_tracked(THREAD, 17, "wake"))["status"] == "in_flight"
    )
    assert script.with_suffix(".called").read_text(encoding="utf-8") == "wake"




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


def test_codex_home_configuration_accepts_unique_absolute_paths(tmp_path):
    from teamup_client._config import ConfigError, read_config

    path = tmp_path / "client.json"
    base = {
        "server_url": "http://127.0.0.1:7891",
        "socket_path": str(tmp_path / "sock"),
        "bindings": [],
    }
    first, second = tmp_path / "primary", tmp_path / "second profile"
    path.write_text(json.dumps(base))
    path.chmod(0o600)
    assert read_config(path).codex_homes == ()
    for homes in ([], [str(first), str(second)]):
        path.write_text(json.dumps({**base, "codex_homes": homes}))
        assert read_config(path).codex_homes == tuple(homes)
    for homes in (None, str(first), ["relative"], [str(first), str(first)], [17]):
        path.write_text(json.dumps({**base, "codex_homes": homes}))
        with pytest.raises(ConfigError, match="codex_homes"):
            read_config(path)


def test_cancelled_rpc_reaps_observer_after_ambiguous_queue_add(monkeypatch, tmp_path):
    import sys

    started = tmp_path / "queue-add-started"
    script = tmp_path / "cli.py"
    script.write_text(
        """import json, sys, time
from pathlib import Path
for line in sys.stdin.buffer:
    req = json.loads(line.decode("utf-8"))
    if "id" not in req:
        continue
    if req["method"] == "thread/queue/add":
        Path(sys.argv[1]).touch()
        time.sleep(30)
    print(json.dumps({"id": req["id"], "result": {"data":[]}}), flush=True)
""",
        encoding="utf-8",
    )
    processes = []
    create_process = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        process = await create_process(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    driver = codex_adapter.CodexDriver(
        (sys.executable, str(script), str(started)), queue_tracking=True
    )

    async def run():
        task = asyncio.create_task(driver.submit_tracked(THREAD, 41, "wake"))
        async with asyncio.timeout(PROCESS_START_TIMEOUT):
            while not started.exists():
                assert not task.done(), "Codex stopped before the queue request"
                await asyncio.sleep(0.01)
        async with asyncio.timeout(3):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert len(processes) == 1 and processes[0].returncode is not None

    asyncio.run(run())


def test_old_completed_turn_cannot_release_a_new_attempt_of_the_same_event(monkeypatch):
    from teamup_client._notices import DispatchSlot

    slot = DispatchSlot(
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
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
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


@pytest.mark.parametrize("case", [
    "exact", "current", "stale", "wrong_id", "digest", "duplicate", "occupied",
    "fallback", "dm", "retract", "same_turn",
])
def test_interrupted_control_requires_later_completion_and_empty_queue(monkeypatch, case):
    marker = "dm-12" if case == "dm" else "control-12"
    item = {
        "type": "userMessage", "clientId": "teamup-wake-" + marker,
        "content": [{"type": "text", "text": "check in"}],
    }
    if case == "wrong_id":
        item["clientId"] += "-other"
    interrupted = {
        "id": "before", "status": "interrupted",
        "items": [item, item] if case == "duplicate" else [item],
    }
    completed = {
        "id": "before" if case == "same_turn" else "after", "status": "completed", "items": [],
    }

    def dispatch(method, params):
        if method == "thread/queue/list":
            occupied = case == "occupied" and params["limit"] == 1
            return {"data": [queued_batch()] if occupied else []}
        if case == "current":
            return {"data": [interrupted]}
        if case == "stale":
            return {"data": [interrupted, completed]}
        if "cursor" not in params:
            return {"data": [completed], "nextCursor": "older"}
        return {"data": [interrupted]}

    rpc_fixture(monkeypatch, dispatch)
    driver = codex_adapter.CodexDriver(("scratch-cli",), queue_tracking=True)
    result = asyncio.run(driver.inspect_in_flight(
        THREAD, marker, None if case == "fallback" else "q7", retract=case == "retract",
        control_digest=hashlib.sha256(b"wrong" if case == "digest" else b"check in").hexdigest(),
    ))
    assert result == ("interrupted_control" if case == "exact" else "ambiguous")
