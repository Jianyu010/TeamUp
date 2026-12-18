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
