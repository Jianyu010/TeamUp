import json

import pytest

from scripts.ci import nightly, results

SHA = "a" * 40


@pytest.fixture
def incoming(tmp_path):
    parts = {
        "nightly/summary.json": ("nightly", ("NS-01",)),
        "nightly_macos/scenarios.json": ("nightly_macos", ("NS-31A", "NS-31B")),
        "nightly_linux_updates/scenarios.json": ("nightly_linux_updates", ("NS-32",)),
    }
    for path, (suite, ids) in parts.items():
        payload = {
            "schema": 1,
            "suite": suite,
            "sha": SHA,
            "scenarios": [{"id": id_, "status": "pass"} for id_ in ids],
            "metrics": [],
        }
        part = tmp_path / path
        part.parent.mkdir()
        part.write_text(json.dumps(payload))
    return tmp_path


def report(incoming, *, enabled=True, base="success", mac="success", linux="success"):
    return nightly.judge(
        incoming,
        expected_sha=SHA,
        deployment_enabled=enabled,
        conclusions={"base": base, "macos": mac, "linux-updates": linux},
    )


def test_undeployed_lanes_are_visible_without_blocking_existing_nightly(incoming):
    summary = report(incoming, enabled=False, mac="skipped", linux="skipped")
    assert not results.red(summary)
    assert [(row["id"], row["status"]) for row in summary["scenarios"]] == [
        ("NS-01", "pass"),
        ("deployment-e2e", "skip"),
    ]


def test_all_required_evidence_is_part_of_a_green_nightly(incoming):
    summary = report(incoming)
    assert not results.red(summary)
    assert [row["id"] for row in summary["scenarios"]] == [
        "NS-01",
        "NS-31A",
        "NS-31B",
        "NS-32",
    ]


def test_duplicate_scenario_id_across_lanes_fails(incoming):
    path = incoming / "nightly/summary.json"
    data = json.loads(path.read_text())
    data["scenarios"].append({"id": "NS-31A", "status": "pass"})
    path.write_text(json.dumps(data))
    assert results.red(report(incoming))[0]["id"] == "macos"


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled", ""])
def test_required_job_must_succeed_even_if_artifact_looks_green(incoming, conclusion):
    assert results.red(report(incoming, linux=conclusion))[0]["id"] == "linux-updates"


@pytest.mark.parametrize(
    "defect",
    [
        "absent",
        "invalid_json",
        "wrong_sha",
        "wrong_suite",
        "empty",
        "missing",
        "skipped",
        "duplicate",
        "bad_status",
    ],
)
def test_required_lane_evidence_must_be_complete_and_from_the_tested_commit(
    incoming, defect
):
    path = incoming / "nightly_macos/scenarios.json"
    data = json.loads(path.read_text())
    if defect == "absent":
        path.unlink()
    elif defect == "invalid_json":
        path.write_text("{")
    else:
        if defect == "wrong_sha":
            data["sha"] = "b" * 40
        elif defect == "wrong_suite":
            data["suite"] = "weekly"
        elif defect == "empty":
            data["scenarios"] = []
        elif defect == "missing":
            data["scenarios"].pop()
        elif defect == "skipped":
            data["scenarios"][0]["status"] = "skip"
        elif defect == "duplicate":
            data["scenarios"].append(data["scenarios"][0])
        elif defect == "bad_status":
            data["scenarios"][0]["status"] = "pending"
        path.write_text(json.dumps(data))
    summary = report(incoming)
    assert results.red(summary)[0]["id"] == "macos"
    assert summary["scenarios"][-1]["id"] == "NS-32"
