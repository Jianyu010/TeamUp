import json

import pytest

from scripts.ci import results
from tests.scenarios import _results


def part(path, ids, status="pass", name="perf.json"):
    rows = [_results.scenario_entry(i, i, status, 1) for i in ids]
    file = path / name
    file.write_text(json.dumps(_results.document("weekly", None, rows, [])))
    return file


def merged(
    tmp_path, linux=("NP-01",), win=("NP-01",), status="pass", exclusions=None, **kw
):
    parts = [part(tmp_path, ["WE-01"], name="agents.json"), part(tmp_path, linux)]
    windows = part(tmp_path, win, status, "perf-windows.json")
    return results.merge(
        "weekly", parts, windows_part=windows, exclusions=exclusions, **kw
    )


def ids(summary):
    return [(r["id"], r["detail"]) for r in results.red(summary)]


def test_weekly_covered_is_green_and_keeps_both_platforms(tmp_path):
    summary = merged(tmp_path)
    assert not results.red(summary)
    assert [
        results.platform_of(r) for r in summary["scenarios"] if r["id"] == "NP-01"
    ] == [
        "linux",
        "windows",
    ]


def test_weekly_agents_are_not_required_on_windows(tmp_path):
    assert not results.red(merged(tmp_path))  # WE-01 has no Windows result


def test_weekly_windows_missing_job_skip_and_gap_are_red(tmp_path):
    assert ids(merged(tmp_path, status="skip")) == [
        ("windows-coverage", "Windows result missing or skipped: NP-01")
    ]
    assert ids(merged(tmp_path, win=("NP-9",))) == [
        ("windows-coverage", "Windows result missing or skipped: NP-01")
    ]
    for conclusion in ("cancelled", "timed_out"):
        [(lane, detail)] = ids(merged(tmp_path, windows_conclusion=conclusion))
        assert lane == "windows-perf" and "Windows job" in detail


def test_weekly_missing_windows_file_names_windows(tmp_path):
    parts = [part(tmp_path, ["NP-01"])]
    summary = results.merge("weekly", parts, windows_part=tmp_path / "nope.json")
    [(lane, detail)] = ids(summary)
    assert lane == "windows-perf" and "Windows" in detail


@pytest.mark.parametrize("bad", [{"NP-01": ""}, {"NP-404": "why"}])
def test_weekly_bad_exclusions_are_red(tmp_path, bad):
    assert any(
        i == "windows-exclusions" for i, _ in ids(merged(tmp_path, exclusions=bad))
    )


def test_weekly_exclusion_allows_a_gap(tmp_path):
    assert not results.red(merged(tmp_path, win=("NP-9",), exclusions={"NP-01": "why"}))


def test_nightly_exclusions_do_not_reach_the_weekly(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps({"windows_exclusions": {"nightly": {"NP-01": "why"}, "weekly": {}}})
    )
    assert results.windows_exclusions("nightly", policy) == {"NP-01": "why"}
    weekly = results.windows_exclusions("weekly", policy)
    assert ids(merged(tmp_path, win=("NP-9",), exclusions=weekly))


def test_policy_without_exclusions_is_empty(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text("{}")
    assert results.windows_exclusions("nightly", policy) == {}


def test_weekly_off_matches_linux_only_merge(tmp_path):
    parts = [part(tmp_path, ["WE-01"], name="agents.json"), part(tmp_path, ["NP-01"])]
    summary = results.merge("weekly", parts)
    assert all("platform" not in r for r in summary["scenarios"])
    assert not results.red(summary)
    assert "(Windows)" not in results.markdown(summary)


def test_markdown_marks_windows_rows(tmp_path):
    assert "NP-01 (Windows)" in results.markdown(merged(tmp_path))


def test_merge_cli_flags_go_together(tmp_path):
    with pytest.raises(SystemExit):
        results.main(
            [
                "merge",
                "--suite",
                "weekly",
                "--out",
                str(tmp_path / "o"),
                "--windows-perf",
                "x",
                str(tmp_path / "p"),
            ]
        )


def test_status_names_the_platform_of_each_failure(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    failed = {"id": "NS-07", "title": "Messages", "status": "fail"}
    summary = tmp_path / "summary.json"
    summary.write_text(
        json.dumps({"scenarios": [failed, failed | {"platform": "windows"}]})
    )
    assert results.main(["status", str(summary)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "::error::NS-07 Messages: fail",
        "::error::NS-07 (Windows) Messages: fail",
    ]


@pytest.mark.parametrize("rows", [["not an object"], {"id": "NP-01"}])
@pytest.mark.parametrize("key", ["scenarios", "metrics"])
def test_weekly_malformed_windows_rows_name_windows(tmp_path, key, rows):
    linux = part(tmp_path, ["NP-01"])
    windows = tmp_path / "perf-windows.json"
    windows.write_text(json.dumps({"scenarios": [], "metrics": []} | {key: rows}))
    summary = results.merge("weekly", [linux], windows_part=windows)
    [(lane, detail)] = ids(summary)
    assert lane == "windows-perf" and "Windows" in detail


def test_a_non_ascii_detail_survives_the_round_trip(tmp_path):
    # A Windows traceback can carry "…" or any other non-ASCII text. The judge
    # reads every results file as UTF-8, so the writer has to write UTF-8
    # whatever the platform's default encoding is.
    detail = 'Locator expected to have text "Reconnecting…" — 期望值'
    rows = [_results.scenario_entry("NS-33A", "Maintenance", "fail", 1, detail)]
    path = tmp_path / "scenarios.json"
    _results.write(path, _results.document("nightly", None, rows, []))
    assert path.read_bytes().decode("utf-8")
    summary = results.merge("nightly_windows", [path])
    [row] = [r for r in summary["scenarios"] if r["id"] == "NS-33A"]
    assert row["detail"] == detail


@pytest.mark.parametrize("status", ["pass", "fail", "error", "skip"])
def test_every_named_windows_cover_must_pass(tmp_path, status):
    exclusions = {"NP-22": "covered-by: NP-11, NS-01 (history)"}
    summary = merged(
        tmp_path,
        linux=("NP-22", "NP-11", "NS-01"),
        win=("NP-11", "NS-01"),
        status=status,
        exclusions=exclusions,
    )
    if status == "pass":
        assert not ids(summary)
    else:
        assert any(
            lane == "windows-exclusions" and "NP-11" in detail and "NS-01" in detail
            for lane, detail in ids(summary)
        )


@pytest.mark.parametrize("reference", ["NP-11", "NP-1I", "", "NP-01, NP-11", "NP-01,"])
def test_unknown_missing_or_malformed_cover_is_red(tmp_path, reference):
    summary = merged(
        tmp_path,
        linux=("NP-22", "NP-01"),
        win=("NP-01",),
        exclusions={"NP-22": f"covered-by: {reference} (history)"},
    )
    assert any(
        lane == "windows-exclusions" and "NP-22" in detail
        for lane, detail in ids(summary)
    )


def test_excluded_cover_is_red_even_if_it_ran(tmp_path):
    summary = merged(
        tmp_path,
        linux=("NP-11", "NP-22"),
        win=("NP-11",),
        exclusions={
            "NP-22": "covered-by: NP-11 (paging)",
            "NP-11": "no-equivalent: private",
        },
    )
    assert any(
        lane == "windows-exclusions" and "NP-11" in detail
        for lane, detail in ids(summary)
    )


def test_weekly_cannot_use_a_nightly_cover(tmp_path):
    linux = part(tmp_path, ["NP-22", "NP-11"])
    windows = part(tmp_path, ["NP-11"], name="other.json")
    data = json.loads(windows.read_text())
    windows.write_text(json.dumps(data | {"suite": "nightly"}))
    summary = results.merge(
        "weekly",
        [linux],
        windows_part=windows,
        exclusions={"NP-22": "covered-by: NP-11 (paging)"},
    )
    assert any(
        lane == "windows-perf" and "suite" in detail for lane, detail in ids(summary)
    )


def test_pytest_node_cover_is_checked_by_pr_gate(tmp_path):
    assert not ids(
        merged(
            tmp_path,
            win=(),
            exclusions={
                "NP-01": "covered-by: tests/system/test_example.py::test_one (fixture)"
            },
        )
    )


def test_weekly_cover_from_another_revision_is_red(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMUP_SHA", "current")
    linux = part(tmp_path, ["NP-22", "NP-11"])
    monkeypatch.setenv("TEAMUP_SHA", "other")
    windows = part(tmp_path, ["NP-11"], name="other.json")
    monkeypatch.setenv("TEAMUP_SHA", "current")
    summary = results.merge(
        "weekly",
        [linux],
        windows_part=windows,
        exclusions={"NP-22": "covered-by: NP-11 (paging)"},
    )
    assert any(
        lane == "windows-perf" and "commit" in detail for lane, detail in ids(summary)
    )


@pytest.mark.parametrize("target", ["NP-11", "NP-1I"])
def test_stray_or_malformed_pass_cannot_cover_an_exclusion(tmp_path, target):
    linux = ("NP-22", target) if target == "NP-1I" else ("NP-22",)
    summary = merged(
        tmp_path,
        linux=linux,
        win=(target,),
        exclusions={"NP-22": f"covered-by: {target} (paging)"},
    )
    assert any(
        lane == "windows-exclusions" and target in detail
        for lane, detail in ids(summary)
    )


def windows_run(tmp_path, *rows, metrics=()):
    """The weekly judged with these Windows rows, each ``(id, status, failure)``."""
    entries = [
        _results.scenario_entry(i, i, status, 1, failure=failure)
        for i, status, failure in rows
    ]
    windows = tmp_path / "perf-windows.json"
    windows.write_text(
        json.dumps(_results.document("weekly", None, entries, list(metrics)))
    )
    parts = [part(tmp_path, [i for i, *_ in rows])]
    return results.merge("weekly", parts, windows_part=windows)


OTHER = ("NP-02", "pass", None)


@pytest.mark.parametrize("status", ["fail", "error"])
def test_a_windows_benchmark_that_was_only_too_slow_warns(tmp_path, capsys, status):
    summary = windows_run(tmp_path, ("NP-01", status, "too_slow"), OTHER)
    assert not results.red(summary)
    file = tmp_path / "summary.json"
    file.write_text(json.dumps(summary))
    assert results.main(["status", str(file)]) == 0
    out = capsys.readouterr().out
    assert "::warning::NP-01 (Windows)" in out and "::error::" not in out
    assert f"| {status} (too slow, recorded only) |" in results.markdown(summary)


@pytest.mark.parametrize("status", ["fail", "error"])
@pytest.mark.parametrize("failure", [None, "", "slow", True, ["too_slow"]])
def test_any_other_windows_benchmark_failure_is_red(tmp_path, status, failure):
    summary = windows_run(tmp_path, ("NP-01", status, failure), OTHER)
    assert ids(summary) == [("NP-01", "")]


def test_too_slow_excuses_neither_a_scenario_nor_linux(tmp_path):
    assert ids(windows_run(tmp_path, ("NS-01", "fail", "too_slow"), OTHER)) == [
        ("NS-01", "")
    ]
    file = tmp_path / "perf.json"
    row = _results.scenario_entry("NP-01", "NP-01", "fail", 1, failure="too_slow")
    # A row in the Linux file cannot claim to be a Windows benchmark either.
    for claim in ({}, {"platform": "windows"}):
        file.write_text(json.dumps(_results.document("weekly", None, [row | claim], [])))
        assert ids(results.merge("weekly", [file])) == [("NP-01", "")]


def test_windows_benchmarks_that_recorded_nothing_are_red(tmp_path):
    slow = ("NP-01", "error", "too_slow")
    assert [i for i, _ in ids(windows_run(tmp_path, slow))] == ["windows-baselines"]
    assert not results.red(windows_run(tmp_path, slow, metrics=[{"id": "NP-01"}]))


@pytest.mark.parametrize(
    ("failure", "measured", "covered"),
    [
        ("too_slow", ["NP-11"], True),
        ("too_slow", ["NP-02"], False),
        ("too_slow", [], False),
        (None, ["NP-11"], False),
    ],
)
def test_a_slow_cover_counts_only_with_its_own_metrics(
    tmp_path, failure, measured, covered
):
    rows = [_results.scenario_entry("NP-11", "NP-11", "fail", 1, failure=failure)]
    windows = tmp_path / "perf-windows.json"
    metrics = [{"id": id_} for id_ in measured]
    windows.write_text(json.dumps(_results.document("weekly", None, rows, metrics)))
    summary = results.merge(
        "weekly",
        [part(tmp_path, ["NP-22", "NP-11"])],
        windows_part=windows,
        exclusions={"NP-22": "covered-by: NP-11 (paging)"},
    )
    lanes = [lane for lane, _ in ids(summary)]
    assert ("windows-exclusions" not in lanes) is covered
