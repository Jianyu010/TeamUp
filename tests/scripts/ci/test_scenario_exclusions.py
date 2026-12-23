"""Workflow interface for selecting and checking reviewed Windows exceptions."""

import json

import pytest

from scripts.ci import scenario_exclusions
from tests.scenarios import conftest


def test_helper_selects_one_suite_and_reports_only_listed_passes(tmp_path, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "windows_exclusions": {
                    "weekly": {
                        "NP-02": "covered-by: tests/example.py::test_two",
                        "NP-01": "no-equivalent: private route",
                    },
                    "nightly": {"NS-01": "no-equivalent: private route"},
                }
            }
        )
    )
    args = ["--suite", "weekly", "--policy", str(policy)]
    assert scenario_exclusions.main(args) == 0
    assert capsys.readouterr().out.splitlines() == ["NP-01", "NP-02"]
    rows = [
        {"id": "NP-01", "status": "fail"},
        {"id": "NP-02", "status": "pass"},
        {"id": "NP-03", "status": "pass"},
    ]
    (tmp_path / "perf.json").write_text(json.dumps({"scenarios": rows}))
    assert scenario_exclusions.main([*args, "report", "--results", str(tmp_path)]) == 0
    (warning,) = capsys.readouterr().out.splitlines()
    assert warning.startswith("::warning::NP-02 passes on Windows")


def test_unreviewed_reason_fails_before_listing_any_id(tmp_path, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {"weekly": {"NP-01": "slow"}}}))
    assert scenario_exclusions.main(["--suite", "weekly", "--policy", str(policy)]) == 1
    assert capsys.readouterr().out.startswith(
        "::error::windows_exclusions.weekly[NP-01]"
    )


def test_report_names_every_missing_result(tmp_path, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "windows_exclusions": {
                    "nightly": {
                        "NP-01": "no-equivalent: test",
                        "NS-01": "no-equivalent: test",
                    }
                }
            }
        )
    )
    args = ["--policy", str(policy), "report", "--results", str(tmp_path)]
    assert scenario_exclusions.main(args) == 1
    output = capsys.readouterr().out
    assert "NS-01" in output and "NP-01" in output
    (tmp_path / "scenarios.json").write_text(
        json.dumps({"scenarios": [{"id": "NS-01", "status": "error"}]})
    )
    assert scenario_exclusions.main(args) == 1
    output = capsys.readouterr().out
    assert "NS-01" not in output and "NP-01" in output
    # Each job names only the IDs it runs, so the other job's are not missing.
    assert scenario_exclusions.main([*args, "--prefix", "NS-"]) == 0
    assert capsys.readouterr().out == ""
    assert scenario_exclusions.main([*args, "--prefix", "NP-"]) == 1
    assert "NP-01" in capsys.readouterr().out
    assert scenario_exclusions.main(["--suite", "weekly", *args]) == 0


@pytest.mark.parametrize("rows", ["private", {"id": "NP-01"}, [42], None, [{}]])
def test_malformed_report_identifies_file_and_missing_id(tmp_path, capsys, rows):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps({"windows_exclusions": {"weekly": {"NP-01": "no-equivalent: test"}}})
    )
    (tmp_path / "perf.json").write_text(json.dumps({"scenarios": rows}))
    assert (
        scenario_exclusions.main(
            [
                "--suite",
                "weekly",
                "--policy",
                str(policy),
                "report",
                "--results",
                str(tmp_path),
            ]
        )
        == 1
    )
    message = capsys.readouterr().out
    assert "perf.json" in message and "NP-01" in message and "private" not in message


def test_scenarios_refuse_both_id_lists(monkeypatch):
    monkeypatch.setenv("TEAMUP_SCENARIO_ONLY", "NS-01")
    monkeypatch.setenv("TEAMUP_SCENARIO_EXCLUDE", "NS-02")
    with pytest.raises(pytest.UsageError, match="conflict"):
        conftest.pytest_collection_modifyitems(None, [])
