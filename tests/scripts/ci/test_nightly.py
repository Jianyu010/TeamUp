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


def _scenario_definitions(pattern):
    root = Path(__file__).resolve().parents[3] / "tests" / "scenarios"
    definitions = defaultdict(list)
    for file in root.glob(pattern):
        for call in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "scenario"
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and isinstance(call.args[0].value, str)
            ):
                definitions[call.args[0].value].append(
                    f"{file.relative_to(root)}:{call.lineno}"
                )
    return definitions


def test_nightly_source_declares_unique_scenario_ids():
    definitions = _scenario_definitions("nightly*/test_*.py")
    assert definitions
    assert {name: paths for name, paths in definitions.items() if len(paths) > 1} == {}


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled", "timed_out", ""])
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


# Windows lane (#601) -----------------------------------------------------------------


def _write(path, suite, ids, *, status="pass", platform=None, metrics=()):
    rows = [
        _results.scenario_entry(i, f"Scenario {i}", status, 1, platform=platform)
        for i in ids
    ]
    doc = _results.document(suite, _results.utc_now(), rows, list(metrics)) | {
        "sha": SHA
    }
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(doc))


@pytest.fixture
def both(incoming):
    _write(incoming / "nightly_windows/summary.json", "nightly_windows", ("NS-01",))
    return incoming


def windows_report(incoming, *, enabled=True, exclusions=None, windows="success"):
    return nightly.judge(
        incoming,
        expected_sha=SHA,
        deployment_enabled=enabled,
        conclusions={"base": "success", "linux-updates": "success", "windows": windows},
        windows_enabled=True,
        windows_exclusions=exclusions,
    )


def details(summary):
    return [(r["id"], r["detail"]) for r in results.red(summary)]


@pytest.mark.parametrize("deployment", [True, False])
def test_windows_covering_linux_is_green_and_both_platforms_stay(both, deployment):
    summary = windows_report(both, enabled=deployment)
    assert not results.red(summary)
    keys = [(results.platform_of(r), r["id"]) for r in summary["scenarios"]]
    assert ("linux", "NS-01") in keys and ("windows", "NS-01") in keys
    assert ("linux", "NS-32") in keys or not deployment


@pytest.mark.parametrize("deployment", [True, False])
def test_deployment_lane_ids_never_need_windows(both, deployment):
    # NS-32 has no Windows result in either case and the suite stays green.
    assert not results.red(windows_report(both, enabled=deployment))


def test_windows_failure_is_red(both):
    _write(
        both / "nightly_windows/summary.json",
        "nightly_windows",
        ("NS-01",),
        status="fail",
    )
    assert [r["id"] for r in results.red(windows_report(both))] == ["NS-01"]


def test_only_a_slow_windows_benchmark_is_excused(both):
    path = both / "nightly_windows/summary.json"
    linux = both / "nightly/summary.json"
    data = json.loads(linux.read_text())
    data["scenarios"].append(_results.scenario_entry("NP-01", "Speed", "pass", 1))
    linux.write_text(json.dumps(data))
    _write(path, "nightly_windows", ("NS-01",))
    assert details(windows_report(both)) == [
        ("windows-coverage", "Windows result missing or skipped: NP-01")
    ]
    windows = json.loads(path.read_text())
    for failure, red in (("too_slow", ["windows-baselines"]), (None, ["NP-01", "windows-baselines"])):
        row = _results.scenario_entry("NP-01", "Speed", "fail", 1, failure=failure)
        path.write_text(json.dumps(windows | {"scenarios": [*windows["scenarios"], row]}))
        assert [r["id"] for r in results.red(windows_report(both))] == red


def test_missing_windows_file_names_windows(both):
    (both / "nightly_windows/summary.json").unlink()
    [(lane, detail)] = details(windows_report(both))
    assert lane == "windows" and "Windows" in detail


def test_windows_results_without_the_linux_base_lane_are_red(both):
    # A Windows-only judgment has no Linux rows to compare against, so it is red
    # rather than a silent pass with the coverage check skipped.
    (both / "nightly/summary.json").unlink()
    summary = windows_report(both)
    assert details(summary) == [
        ("base", "nightly/summary.json: unreadable or missing artifact")
    ]
    assert not any(row["id"] == "windows-coverage" for row in summary["scenarios"])


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", ""])
def test_failed_windows_job_names_windows(both, conclusion):
    assert any(
        "Windows job" in d for _, d in details(windows_report(both, windows=conclusion))
    )


def test_skipped_windows_id_is_red(both):
    _write(
        both / "nightly_windows/summary.json",
        "nightly_windows",
        ("NS-01",),
        status="skip",
    )
    assert details(windows_report(both)) == [
        ("windows-coverage", "Windows result missing or skipped: NS-01")
    ]


def test_uncovered_linux_id_is_red(both):
    _write(both / "nightly_windows/summary.json", "nightly_windows", ("NS-99",))
    assert details(windows_report(both)) == [
        ("windows-coverage", "Windows result missing or skipped: NS-01")
    ]


def test_exclusion_covers_an_id_without_a_windows_result(both):
    _write(both / "nightly_windows/summary.json", "nightly_windows", ("NS-77",))
    assert not results.red(
        windows_report(both, exclusions={"NS-01": "no Windows build"})
    )
    assert details(windows_report(both, exclusions={}))


@pytest.mark.parametrize(
    "exclusions", [{"NS-01": ""}, {"NS-01": "  "}, {"NS-404": "why"}]
)
def test_exclusion_without_reason_or_unknown_id_is_red(both, exclusions):
    assert any(
        i == "windows-exclusions"
        for i, _ in details(windows_report(both, exclusions=exclusions))
    )


def test_excluded_failure_is_red_and_excluded_pass_warns(both, capsys):
    exclusions = {"NS-01": "flaky on Windows"}
    _write(
        both / "nightly_windows/summary.json",
        "nightly_windows",
        ("NS-01",),
        status="fail",
    )
    assert [
        r["id"] for r in results.red(windows_report(both, exclusions=exclusions))
    ] == ["NS-01"]
    assert "::warning::" not in capsys.readouterr().out
    _write(both / "nightly_windows/summary.json", "nightly_windows", ("NS-01",))
    assert not results.red(windows_report(both, exclusions=exclusions))
    assert "::warning::NS-01" in capsys.readouterr().out


def test_unstamped_windows_rows_are_stamped_not_counted_as_linux(both):
    rows = windows_report(both)["scenarios"]
    assert [results.platform_of(r) for r in rows if r["id"] == "NS-01"] == [
        "linux",
        "windows",
    ]


@pytest.mark.parametrize("platform", ["macos", "", None, 3])
def test_unknown_platform_is_rejected(both, platform):
    path = both / "nightly/summary.json"
    data = json.loads(path.read_text())
    data["scenarios"][0]["platform"] = platform
    path.write_text(json.dumps(data))
    assert results.red(windows_report(both))[0]["id"] == "base"


def test_linux_lane_row_claiming_windows_is_rejected(both):
    path = both / "nightly/summary.json"
    data = json.loads(path.read_text())
    data["scenarios"][0]["platform"] = "windows"
    path.write_text(json.dumps(data))
    assert results.red(windows_report(both))[0]["id"] == "base"


def test_windows_metrics_are_stamped(both):
    m = metric("NP-01", "latency", "ms", {"agents": 2}, _results.stats([]))
    _write(
        both / "nightly_windows/summary.json",
        "nightly_windows",
        ("NS-01",),
        metrics=[m],
    )
    summary = windows_report(both)
    assert [x.get("platform") for x in summary["metrics"]] == [None, "windows"]


def test_windows_off_is_exactly_linux_only_output(incoming):
    off = report(incoming)
    # An absent Windows artifact or conclusion has no effect while the lane is off.
    assert off == nightly.judge(
        incoming,
        expected_sha=SHA,
        deployment_enabled=True,
        conclusions={
            "base": "success",
            "linux-updates": "success",
            "windows": "failure",
        },
        windows_exclusions={"NS-01": ""},
    )
    assert all("platform" not in row for row in off["scenarios"] + off["metrics"])


@pytest.mark.parametrize("suite", ["weekly", "nightly"])
def test_scenario_cover_references_exist_in_their_suite(suite):
    from tests.scenarios.perf.__main__ import benchmark_registry

    known = set(benchmark_registry(suite))
    if suite == "nightly":
        known.update(_scenario_definitions("nightly/test_*.py"))
    for source, reason in results.windows_exclusions(suite).items():
        for target in results.covered_by(reason):
            if not results.pytest_node(target):
                assert target in known, f"{suite} {source} references unknown scenario {target}"
