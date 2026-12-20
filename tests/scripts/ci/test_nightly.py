import ast
import json
from collections import defaultdict
from pathlib import Path

import pytest

from scripts.ci import nightly, results
from tests.scenarios import _results
from tests.scenarios.perf.benchmarks import metric

SHA = "a" * 40


@pytest.fixture
def incoming(tmp_path):
    parts = {
        "nightly/summary.json": ("nightly", ("NS-01",)),
        "nightly_linux_updates/scenarios.json": ("nightly_linux_updates", ("NS-32",)),
    }
    for path, (suite, ids) in parts.items():
        scenarios = [
            _results.scenario_entry(id_, f"Scenario {id_}", "pass", 1) for id_ in ids
        ]
        metrics = (
            [metric("NP-01", "latency", "ms", {"agents": 2}, _results.stats([]))]
            if suite == "nightly"
            else []
        )
        payload = _results.document(suite, _results.utc_now(), scenarios, metrics) | {
            "sha": SHA
        }
        part = tmp_path / path
        part.parent.mkdir()
        part.write_text(json.dumps(payload))
    return tmp_path


def report(incoming, *, enabled=True, base="success", linux="success"):
    return nightly.judge(
        incoming,
        expected_sha=SHA,
        deployment_enabled=enabled,
        conclusions={"base": base, "linux-updates": linux},
    )


def test_undeployed_lanes_are_visible_without_blocking_existing_nightly(incoming):
    summary = report(incoming, enabled=False, linux="skipped")
    assert not results.red(summary)
    assert [(row["id"], row["status"]) for row in summary["scenarios"]] == [
        ("NS-01", "pass"),
        ("macos", "skip"),
        ("deployment-e2e", "skip"),
    ]


def test_all_required_evidence_is_part_of_a_green_nightly(incoming):
    summary = report(incoming)
    assert not results.red(summary)
    assert [(row["id"], row["status"]) for row in summary["scenarios"]] == [
        ("NS-01", "pass"),
        ("NS-32", "pass"),
        ("macos", "skip"),
    ]
    assert summary["metrics"][0]["stats"] == _results.stats([])


def test_duplicate_scenario_id_across_lanes_fails(incoming):
    path = incoming / "nightly/summary.json"
    data = json.loads(path.read_text())
    data["scenarios"].append(_results.scenario_entry("NS-32", "Duplicate", "pass", 0))
    path.write_text(json.dumps(data))
    assert results.red(report(incoming))[0]["id"] == "linux-updates"


def test_nightly_source_declares_unique_scenario_ids():
    root = Path(__file__).resolve().parents[3] / "tests" / "scenarios"
    definitions = defaultdict(list)
    for file in root.glob("nightly*/test_*.py"):
        for call in ast.walk(ast.parse(file.read_text())):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "scenario"
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and isinstance(call.args[0].value, str)
            ):
                definitions[call.args[0].value].append(f"{file.relative_to(root)}:{call.lineno}")
    assert definitions
    assert {name: paths for name, paths in definitions.items() if len(paths) > 1} == {}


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
    path = incoming / "nightly_linux_updates/scenarios.json"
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
    assert results.red(summary)[0]["id"] == "linux-updates"
    assert summary["scenarios"][0]["id"] == "NS-01"


@pytest.mark.parametrize(
    ("field", "value"),
    [("schema", True), ("schema", 1.0), ("host", {}), ("started_at", 0)],
)
def test_invalid_header_blocks_base_nightly(incoming, field, value):
    path = incoming / "nightly/summary.json"
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data))
    assert results.red(report(incoming, enabled=False))[0]["id"] == "base"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", []),
        ("detail", None),
        ("duration_s", -1),
        ("duration_s", True),
        ("duration_s", float("nan")),
    ],
)
def test_invalid_scenario_fields_block_nightly(incoming, field, value):
    path = incoming / "nightly_linux_updates/scenarios.json"
    data = json.loads(path.read_text())
    data["scenarios"][0][field] = value
    path.write_text(json.dumps(data))
    assert results.red(report(incoming))[0]["id"] == "linux-updates"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("unit", None),
        ("labels", {"agents": []}),
        ("stats", {"n": 0}),
        ("extra", []),
        ("stats", _results.stats([1]) | {"n": True}),
        ("stats", _results.stats([1]) | {"mean": float("inf")}),
    ],
)
def test_invalid_metric_fields_block_base_nightly(incoming, field, value):
    path = incoming / "nightly/summary.json"
    data = json.loads(path.read_text())
    data["metrics"][0][field] = value
    path.write_text(json.dumps(data))
    assert results.red(report(incoming, enabled=False))[0]["id"] == "base"


@pytest.mark.parametrize(
    ("lane", "suite"),
    [("suites", "nightly"), ("linux-updates", "nightly_linux_updates")],
)
def test_nightly_browser_install_survives_pytest_home_isolation(lane, suite):
    workflow = Path(__file__).resolve().parents[3] / ".github/workflows/nightly.yml"
    job = workflow.read_text().split(f"\n  {lane}:\n")[1].split("\n\n  ")[0]
    # GITHUB_ENV takes effect only in later steps. Both install and pytest
    # must follow the export and neither may replace the private directory.
    steps = job.split("\n      - name:")
    (setup,) = [i for i, step in enumerate(steps) if "PLAYWRIGHT_BROWSERS_PATH" in step]
    assert 'browsers=$(mktemp -d "$RUNNER_TEMP/' in steps[setup]
    assert 'echo "PLAYWRIGHT_BROWSERS_PATH=$browsers" >> "$GITHUB_ENV"' in steps[setup]
    (install,) = [i for i, step in enumerate(steps) if "playwright install" in step]
    (consume,) = [
        i for i, step in enumerate(steps) if f"tests/scenarios/{suite} " in step
    ]
    assert setup < install < consume
    assert "TEAMUP_REQUIRE_BROWSER" in job
