import json
import zipfile
from io import BytesIO

import pytest

from scripts.ci.model_worker import artifact_json, review_payload


def archive(filename, data):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as result:
        result.writestr(filename, json.dumps(data))
    return stream.getvalue()


def test_reads_only_the_expected_artifact_member():
    assert artifact_json(archive("result.json", {"ok": True})) == {"ok": True}
    with pytest.raises(ValueError, match="result.json"):
        artifact_json(archive("../result.json", {"ok": True}))


def test_review_requires_comment_on_the_requested_head():
    sha = "a" * 40
    review = {"commit_id": sha, "event": "COMMENT", "body": "Review", "extra": 1}
    assert review_payload(review, sha) == {
        "commit_id": sha,
        "event": "COMMENT",
        "body": "Review",
        "comments": [],
    }
    with pytest.raises(ValueError, match="requested head"):
        review_payload({**review, "commit_id": "b" * 40}, sha)
    with pytest.raises(ValueError, match="comment review"):
        review_payload({**review, "event": "APPROVE"}, sha)


def test_review_is_discarded_if_head_moves_while_worker_runs(monkeypatch):
    from scripts.ci import model_worker

    sha = "a" * 40

    class Pulls:
        def __init__(self):
            self.calls = []

        def call(self, method, path, body=None):
            self.calls.append((method, path))
            head = sha if len(self.calls) == 1 else "b" * 40
            return {"state": "open", "draft": False, "head": {"sha": head}}

    pulls = Pulls()
    monkeypatch.setattr(
        model_worker,
        "result",
        lambda *args, **kwargs: {
            "commit_id": sha,
            "event": "COMMENT",
            "body": "Review",
        },
    )
    model_worker.publish_review(pulls, 7, sha, "0")
    assert pulls.calls == [("GET", "/pulls/7"), ("GET", "/pulls/7")]


def test_dispatch_reads_only_the_artifact_of_its_own_private_run(monkeypatch):
    from scripts.ci import model_worker

    monkeypatch.setenv("TEAMUP_MODEL_WORKER_TOKEN", "worker-token")
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    endpoints = {
        "/actions/workflows/model.yml/dispatches": {"workflow_run_id": 456},
        "/actions/runs/456": {"status": "completed", "conclusion": "success"},
        "/actions/runs/456/artifacts": {
            "artifacts": [
                {"name": "model-result-1234-1", "id": 1, "expired": False},
                {"name": "model-result-1234-2", "id": 2, "expired": False},
            ]
        },
    }

    def worker_api(token, path, data=None):
        assert token == "worker-token"
        if data:
            assert json.loads(data)["inputs"]["request"] == "1234-2"
        if path == "/actions/artifacts/2/zip":
            return archive("result.json", {"answer": "test"})
        return json.dumps(endpoints[path]).encode()

    monkeypatch.setattr(model_worker, "worker_api", worker_api)
    assert model_worker.result("label", prompt="{}") == {"answer": "test"}


def test_agent_evidence_must_match_the_complete_scenario_catalog():
    from scripts.ci.model_worker import weekly_result
    from tests.scenarios.weekly.scenarios import SCENARIOS

    sha = "a" * 40
    rows = [{"id": scenario.id, "status": "pass"} for scenario in SCENARIOS]
    report = {"schema": 1, "suite": "weekly", "sha": sha, "scenarios": rows}
    assert weekly_result(report, sha) == report
    with pytest.raises(ValueError, match="missing"):
        weekly_result({**report, "scenarios": rows[:-1]}, sha)
    with pytest.raises(ValueError, match="duplicate"):
        weekly_result({**report, "scenarios": [*rows, rows[0]]}, sha)
    with pytest.raises(ValueError, match="status"):
        weekly_result(
            {**report, "scenarios": [{**rows[0], "status": "skip"}, *rows[1:]]}, sha
        )


def test_review_uses_dedicated_text_settings_without_changing_labels(monkeypatch):
    from scripts.ci import model_worker

    payloads = []

    def worker(kind, *, prompt):
        assert kind == "label"
        payloads.append(json.loads(prompt))
        return {"answer": '{"findings":[]}'}

    monkeypatch.setattr(model_worker, "result", worker)
    messages = [{"role": "user", "content": "untrusted patch"}]
    model_worker.ask_for_text(messages, "model", 6000)
    model_worker.ask_for_labels(messages, "model", 6000)
    assert payloads[0].pop("purpose") == "fork_review"
    assert (
        payloads[0]
        == payloads[1]
        == {
            "messages": messages,
            "model": "model",
            "max_tokens": 6000,
        }
    )


@pytest.mark.parametrize(
    ("statuses", "seconds", "reason", "expected_title"),
    [
        (["queued"], 900, "queued_timeout", "queued"),
        (["queued", "in_progress"], 6300, "running_timeout", "in progress"),
        (["private-detail"], 6300, "collection_error", "collection failed"),
    ],
)
def test_weekly_collection_timeout_is_red_and_sanitized(
    tmp_path, monkeypatch, capsys, statuses, seconds, reason, expected_title
):
    from scripts.ci import model_worker, results

    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("TEAMUP_MODEL_WORKER_TOKEN", "private-detail")
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("TEAMUP_SHA", "a" * 40)
    monkeypatch.setattr("sys.argv", ["model_worker", "weekly"])
    elapsed = 0
    dispatches = []
    cancellations = []

    def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    def api(token, path, data=None):
        if path.endswith("/cancel"):
            cancellations.append((path, data))
            raise TimeoutError("private-detail")
        if data:
            dispatches.append(path)
            return b'{"workflow_run_id":456}'
        assert path == "/actions/runs/456"
        return json.dumps(
            {"status": statuses[min(elapsed // 900, len(statuses) - 1)]}
        ).encode()

    monkeypatch.setattr(model_worker, "worker_api", api)
    monkeypatch.setattr(model_worker.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(model_worker.time, "sleep", sleep)
    with pytest.raises(SystemExit) as failure:
        model_worker.main()
    assert failure.value.code
    assert elapsed == seconds
    assert dispatches == ["/actions/workflows/model.yml/dispatches"]
    assert cancellations == (
        [("/actions/runs/456/cancel", b"{}")] if reason == "queued_timeout" else []
    )
    assert output.read_text() == f"agent_failure={reason}\n"
    assert not (tmp_path / "agents.json").exists()
    monkeypatch.setenv("TEAMUP_WEEKLY_AGENT_FAILURE", reason)
    summary = tmp_path / "summary.json"
    assert (
        results.main(
            [
                "merge",
                "--suite",
                "weekly",
                "--out",
                str(summary),
                "agents.json",
                "perf.json",
            ]
        )
        == 0
    )
    assert results.main(["status", str(summary)]) == 1
    out = capsys.readouterr()
    assert "private-detail" not in out.out + out.err + summary.read_text()
    assert expected_title in out.out
    assert "perf.json was not produced" in out.out


def test_agent_failure_is_explanatory_only(monkeypatch, tmp_path):
    from scripts.ci import results

    part = tmp_path / "agents.json"
    monkeypatch.setenv("TEAMUP_WEEKLY_AGENT_FAILURE", "private-detail")
    assert "private-detail" not in json.dumps(results.merge("weekly", [part]))
    monkeypatch.setenv("TEAMUP_WEEKLY_AGENT_FAILURE", "queued_timeout")
    assert "queued" not in json.dumps(results.merge("nightly", [part]))
    part.write_text(json.dumps({"scenarios": [{"id": "WE-01", "status": "fail"}]}))
    assert results.red(results.merge("weekly", [part])) == [
        {"id": "WE-01", "status": "fail"}
    ]


def test_weekly_delayed_start_still_accepts_matching_artifact(monkeypatch):
    from scripts.ci import model_worker

    monkeypatch.setenv("TEAMUP_MODEL_WORKER_TOKEN", "worker-token")
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    statuses = iter(["queued", "in_progress", "completed"])
    clock = iter([0, 0, 0, 900, 1200])
    monkeypatch.setattr(model_worker.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(model_worker.time, "sleep", lambda _: None)
    sha = "a" * 40
    report = {
        "schema": 1,
        "suite": "weekly",
        "sha": sha,
        "scenarios": [
            {"id": name, "status": "pass"}
            for name in model_worker.load_policy()["weekly_agent_scenarios"]
        ],
    }

    def api(token, path, data=None):
        if data:
            return b'{"workflow_run_id":456}'
        if path == "/actions/runs/456":
            return json.dumps(
                {"status": next(statuses), "conclusion": "success"}
            ).encode()
        if path == "/actions/runs/456/artifacts":
            return (
                b'{"artifacts":[{"id":2,"expired":false,"name":"model-result-1234-1"}]}'
            )
        assert path == "/actions/artifacts/2/zip"
        return archive("result.json", report)

    monkeypatch.setattr(model_worker, "worker_api", api)
    value = model_worker.result("weekly", sha=sha)
    assert model_worker.weekly_result(value, sha) == report


@pytest.mark.parametrize("kind", ["weekly", "review", "label"])
def test_only_queued_weekly_cancels_its_dispatch(monkeypatch, kind):
    from scripts.ci import model_worker

    monkeypatch.setenv("TEAMUP_MODEL_WORKER_TOKEN", "worker-token")
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    elapsed = 0
    writes = []

    def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    def api(token, path, data=None):
        if data is not None:
            writes.append(path)
            return b'{"workflow_run_id":789}'
        assert path == "/actions/runs/789"
        return b'{"status":"queued"}'

    monkeypatch.setattr(model_worker, "worker_api", api)
    monkeypatch.setattr(model_worker.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(model_worker.time, "sleep", sleep)
    with pytest.raises(TimeoutError):
        model_worker.result(kind)
    expected = ["/actions/workflows/model.yml/dispatches"]
    if kind == "weekly":
        expected.append("/actions/runs/789/cancel")
    assert writes == expected
