"""The exclusion probe is informational and cannot replace the weekly verdict."""

from pathlib import Path


def test_exclusion_probe_runs_after_upload_and_cannot_change_the_job_conclusion():
    workflow = Path(__file__).resolve().parents[3] / ".github/workflows/weekly.yml"
    windows = workflow.read_text(encoding="utf-8").split("\n  windows:\n", 1)[1]
    job, report = windows.split("\n  report:\n", 1)
    steps = job.split("\n      - ")
    (upload,) = [step for step in steps if "actions/upload-artifact@" in step]
    (probe,) = [
        step for step in steps if "scenario_exclusions --suite weekly report" in step
    ]
    assert steps.index(upload) < steps.index(probe)
    assert "path: results/weekly/perf.json" in upload
    assert "continue-on-error:" not in upload
    assert "\n        continue-on-error: true\n" in probe
    assert "dir=results/weekly_windows_excluded" in probe
    assert '--out "$dir/perf.json"' in probe
    assert "weekly_windows_excluded" not in report
    assert "WINDOWS_CONCLUSION: ${{ needs.windows.result }}" in report
    assert '--windows-conclusion "$WINDOWS_CONCLUSION"' in report
